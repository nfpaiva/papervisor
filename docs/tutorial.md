# Tutorial: screen a review in the browser

This tutorial walks through a small review from the first command to the PRISMA counts and the list of included papers. You will:

1. build a review from the example protocol in this repository;
2. open it in papervisor's web UI;
3. screen records at title/abstract;
4. add a full text and decide on it;
5. follow your progress in the PRISMA flow;
6. export the papers you included, for a reference manager or a LaTeX bibliography.

Everything runs on your computer, and the example needs no internet access. It takes about 15 minutes.

## The review process at a glance

A systematic review with papervisor moves through these steps. Each step reads and writes the same review folder (`--out`), so you can stop after any step, and repeat any of them.

Each step is done either by **you**, a person, or by **papervisor automatically**, following fixed rules. **No step in this tutorial uses an LLM or any other AI model.** papervisor has two optional LLM features, which are not part of the flow below. [Who does what](#who-does-what-people-rules-and-llms) explains the split.

```mermaid
flowchart TD
    P["1 Plan · you<br/>write protocol.yaml"] --> S["2 Search · automatic<br/>papervisor search"]
    S --> D["3 Merge · automatic<br/>papervisor dedupe"]
    D --> TA["4 Screen titles and abstracts · you<br/>browser, or<br/>papervisor import-decisions"]
    TA -->|included or borderline| F["5 Get full texts · automatic<br/>papervisor fulltext;<br/>you give a link or file if none is found"]
    F --> FT["6 Screen full texts · you<br/>browser, or<br/>papervisor import-decisions"]
    FT -->|included| R["8 Report · automatic<br/>PRISMA counts, corpus.csv,<br/>included papers as BibTeX or RIS"]
    FT -->|included| SB["7 Snowball · automatic<br/>papervisor snowball, then dedupe"]
    SB -->|new records| TA
    TA -.->|excluded| R
    FT -.->|excluded| R
    classDef you fill:#e6f4ea,stroke:#1e7e34,color:#111
    classDef auto fill:#e8f0fe,stroke:#1a56b0,color:#111
    class P,TA,FT you
    class S,D,F,SB,R auto
```

Green steps are yours; blue steps are papervisor's.

| Step | Who | What happens | Where | What it writes in the review folder | In this tutorial |
|---|---|---|---|---|---|
| 1 Plan | **You** | You write the sources, synonym blocks and queries, once | your editor; `papervisor protocol validate` | nothing: `protocol.yaml` lives where you keep it | [1](#1-write-the-search-queries) |
| 2 Search | Automatic | papervisor sends your queries to each source and keeps every response; Publish or Perish exports are read as they are | `papervisor search` | `runs/{timestamp}/`: raw responses and the records of each query | [2](#2-build-the-example-review) |
| 3 Merge | Automatic | Records of the same paper are merged by DOI, source id, or title (with the same year, or the same first author); doubtful pairs are listed for you to check, not merged | `papervisor dedupe` | `corpus.jsonl`, `corpus.csv`, `dedupe_report.md`, `prisma.json` | [2](#2-build-the-example-review) |
| 4 Screen titles and abstracts | **You** | You include, exclude or mark borderline, with a criterion | browser, or `papervisor import-decisions` | the decision and its history, in `corpus.jsonl` | [3](#3-open-the-review-in-the-browser) to [7](#7-decide-at-titleabstract) |
| 5 Get full texts | Automatic, then **you** | papervisor tries open-access links, arXiv and DOI lookups, and extracts the text; when it finds nothing, you give a link or upload the file | `papervisor fulltext`, or the record page | `fulltext/`: each PDF and its extracted text | [8](#8-add-the-full-text) |
| 6 Screen full texts | **You** | You decide again, on the full text | browser, or `papervisor import-decisions` | the full-text decision, in `corpus.jsonl` | [9](#9-decide-at-full-text) |
| 7 Snowball | Automatic | papervisor collects the references and citations of the included papers (at either stage) and of the protocol's seeds; you decide when to run it | `papervisor snowball`, then `papervisor dedupe` | new records, which go back to step 4 | [12](#12-beyond-the-browser) |
| 8 Report | Automatic | papervisor counts the records at each PRISMA 2020 stage from the decisions | the browser's overview, `papervisor prisma`, `corpus.csv`, `papervisor export` | `prisma.json`, recomputed after every decision; a reference list when you export one | [10](#10-follow-your-progress), [11](#11-export-the-included-papers) |

- **Searching again:** after you change the protocol or add an export, rerun steps 2 and 3. New records join the corpus with no decision, and every record already in it keeps its `record_id` and its decisions.
- **A common place to stop:** when snowballing finds no new records worth screening. The PRISMA counts then describe the whole review.

### Who does what: people, rules and LLMs

**You decide.** You write the protocol, make every screening decision, and choose when to search again, snowball or stop. In the browser, each of your decisions is stored with your `--reviewer` name and marked as a person's decision: the record page shows "(person)" next to it.

**papervisor follows fixed rules.** Searching, merging, finding full texts, extracting text and counting are ordinary programs, with no AI model. The same inputs give the same result: running `dedupe` twice on the same runs writes the same corpus, and every rule is described in the reference pages listed in the [README](../README.md#commands). The sources rank and return results by their own methods; papervisor keeps what they return, as it arrived, in `runs/`.

**An LLM advises and never decides.** papervisor has two optional LLM features, both paid and both off unless you run them:

- **Search review:** an LLM reviews your search strategy and suggests changes. You accept or reject each one (see [Reviewing the search strategy](protocol-and-search.md#reviewing-the-search-strategy)).
- **Second screener:** an LLM screens the same records as you. Its answers are kept apart from your decisions, stay hidden until you have decided, and never count in PRISMA (see the [LLM screener tutorial](tutorial-llm-screener.md)).

If you screen with another tool, such as a script or an LLM outside papervisor, you bring its decisions in with `import-decisions`:

- **Marked as not a person's:** an imported decision counts as a person's only if its row says `human_override` is `true`. Leave it out for an LLM's decisions, and name the model in `screened_by` (or `--screened-by`).
- **Your decisions win:** a decision that is not a person's never replaces one that is. The import keeps yours and says so (`--force` overrides this).
- **Traceable:** the record's history shows who made each decision and where it came from: `web` for the browser, the file name for an import.
- **Still yours to check:** you can open any such record in the browser and decide again. Your decision becomes the current one, and the LLM's stays in the history.

## Before you start

You need Python 3.12 or newer, with papervisor installed from a clone of this repository:

```bash
git clone https://github.com/nfpaiva/papervisor.git
cd papervisor
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e .
papervisor --help   # lists protocol, search, dedupe, ..., web, migrate
```

If `papervisor` is "command not found", the environment is not active (`source .venv/bin/activate`), or it was made with an older Python: check with `python --version`.

## 1. Write the search queries

You write the search once, in a **protocol**: a YAML file that names the sources to search and the queries to run. You do not write each source's query syntax. You list the concepts of your question and their synonyms, and papervisor writes the exact query string for every source.

The repository's example, [examples/protocol.example.yaml](../examples/protocol.example.yaml), asks: *how is AI used for real-time decisions in contact centers?* Its search part:

```yaml
sources: [openalex, semantic_scholar, arxiv, gscholar_pop]
year_from: 2015
year_to: 2025
language: en
max_results_per_query: 500

blocks:
  setting:
    - call center
    - contact center
    - customer service center
  ai_methods:
    - machine learning
    - artificial intelligence
    - reinforcement learning
    - optimization
  decisions:
    - real-time decision
    - routing
    - workforce management
    - scheduling

queries:
  q1:
    title: Real-time decision systems
    blocks: [setting, ai_methods, decisions]
    rq: [RQ1]
    pop_csv: pop/q1.csv
  q2:
    title: AI in contact centers, broad
    blocks: [setting, ai_methods]
    rq: [RQ1, RQ2]
    pop_csv: pop/q2.csv
    max_results: 1000
```

### Blocks: one concept, its synonyms joined by OR

A **block** is a named list of words and phrases that mean the same concept. A paper matches the block if it uses any of them: `setting` matches "call center" **or** "contact center" **or** "customer service center".

- **One concept per block:** the setting, the method and the outcome, each in its own block.
- **Write phrases plainly:** no quotes, parentheses or commas. papervisor puts quotes around phrases of several words and the parentheses around each block, in each source's syntax.
- **Spelling variants and abbreviations:** list each one you want found, such as both "call center" and "call centre", or "artificial intelligence" and "AI".

### Queries: blocks joined by AND

A **query** lists the blocks it combines, and a paper must match **every** block. `q1` is *setting* AND *ai_methods* AND *decisions*: papers about AI for decisions in contact centers. `q2` leaves out *decisions*, so it is broader and finds more.

| Field | What it is |
|---|---|
| `blocks` | The blocks to combine with AND |
| `title` | A name for the query, shown in reports |
| `rq` | The research questions it serves, as tags |
| `max_results` | The most results to take per source, instead of `max_results_per_query` |
| `pop_csv` | For Google Scholar: the Publish or Perish export of this query (see below) |

The settings at the top apply to every query: `sources`, the years (`year_from`, `year_to`; either can be left out) and `language`. `max_results_per_source` takes fewer results from one source than from the others, whatever the query's own limit (`max_results_per_source: {gscholar_serpapi: 200}`). Only OpenAlex can filter by language.

### See the exact query each source receives

```bash
papervisor protocol queries --protocol examples/protocol.example.yaml
```

For `q1`, papervisor writes:

| Source | Query sent |
|---|---|
| OpenAlex (searches titles and abstracts) | `("call center" OR "contact center" OR "customer service center") AND ("machine learning" OR "artificial intelligence" OR "reinforcement learning" OR optimization) AND ("real-time decision" OR routing OR "workforce management" OR scheduling)` |
| Semantic Scholar | `("call center" \| "contact center" \| "customer service center") + ("machine learning" \| ...) + ("real-time decision" \| ...)` |
| arXiv | `((all:"call center" OR all:"contact center" OR ...) AND (...) AND (...)) AND submittedDate:[201501010000 TO 202512312359]` |
| Google Scholar (`gscholar_pop`, `gscholar_serpapi`) | the same string as OpenAlex, to paste into Publish or Perish or sent to SerpApi |

The years and language go in each source's own filters, and the output says when a source cannot apply one ("not applied: language"). Run this command after every change to the protocol, before searching. `papervisor protocol validate` checks the file and lists every problem with its location, such as a query that names a block that does not exist.

### Google Scholar, through Publish or Perish

Google Scholar has no API and refuses automated requests, so papervisor cannot search it directly. Instead:

1. Copy the `gscholar_pop` query that `papervisor protocol queries --protocol examples/protocol.example.yaml --source gscholar_pop` prints.
2. In [Publish or Perish](https://harzing.com/resources/publish-or-perish), run it as a Google Scholar search, with the same years and maximum number of results.
3. Export the results as CSV, and save the file next to the protocol, for example `pop/q1.csv`.
4. Set the query's `pop_csv` to that path. `papervisor search` then imports the file as that query's Google Scholar results.

The other sources apply the protocol's years themselves. An export holds whatever years were entered in Publish or Perish, so `papervisor search` leaves out the rows dated outside `year_from`-`year_to`, and says how many. A row without a year is kept.

A query without an export is reported as `missing_import`, and the other sources are searched anyway.

### Google Scholar, through SerpApi

[SerpApi](https://serpapi.com) is a paid service, with a free tier, that returns Google Scholar's results. With it, papervisor searches Google Scholar itself and no export is needed:

1. Create a SerpApi account and set its key in the shell that runs papervisor: `export SERPAPI_API_KEY=...`.
2. Put `gscholar_serpapi` in the protocol's `sources`, in place of `gscholar_pop` or next to it.
3. Run `papervisor search` as for the other sources.

- **Cost:** SerpApi counts one search per request, and a request returns at most 20 results. A query of 200 results costs 10 searches of the plan's monthly quota, one of 1,000 costs 50. To spend less, cap this source alone with `max_results_per_source: {gscholar_serpapi: 200}` (10 searches per query), which leaves the other sources' limit as it is; `papervisor search --dry-run` lists the searches and their `max` before anything is sent.
- **When the plan is used up:** SerpApi answers HTTP 429, for the month or for the hour. The query fails, keeps the records it has, and says so.
- **What Scholar gives:** the years and language are applied, but a record has no DOI, an excerpt in place of its abstract, and abbreviated author names. `dedupe` matches such records to the other sources' by title and year.
- **In the browser:** the search page leaves `gscholar_serpapi` unticked, so a run spends the plan only when you tick it.

### Raw queries: when blocks are not enough

Blocks express "any of these synonyms, for each of these concepts". For anything else, such as excluding a word or searching one field only, write the query by hand, as **raw** strings, one for each source in `sources`, in that source's own syntax:

```yaml
  q3:
    title: Forecasting, hand-written
    raw:
      openalex: '"call center" AND forecasting'
      semantic_scholar: '"call center" + forecasting'
      arxiv: 'all:"call center" AND all:forecasting'
      gscholar_pop: '"call center" forecasting'
    pop_csv: pop/q3.csv
```

papervisor sends raw strings exactly as written, with the protocol's years and language added as filters. Every source in `sources` needs one, and an OpenAlex string must not contain commas.

### Changing the search later

Edit the protocol and raise its `version` (for example to `"1.1"`), then search and merge again. Each run records the protocol and the exact queries it sent, so you can always tell which version found what. The records already in the corpus keep their ids and decisions.

## 2. Build the example review

Now run the example protocol. It comes with the two Publish or Perish exports it names (`examples/pop/q1.csv` and `q2.csv`), so it can be searched offline.

The output blocks in this section keep the lines that matter here. The commands print more: progress while they run, where they wrote their files, and notes such as a warning that a source matched more loosely than the query reads.

Check the protocol:

```bash
papervisor protocol validate --protocol examples/protocol.example.yaml
```

```text
OK: protocol 'contact_center_ai' version 1.0 (protocol)
  2 queries x 4 sources = 8 searches; 3 seeds; 2 research questions; criteria 2 include, 3 exclude (c-618c2867)
  sources: openalex, semantic_scholar, arxiv, gscholar_pop
  note: language 'en' is not applied by semantic_scholar, arxiv, gscholar_pop
```

The code in brackets after the criteria is their version. It changes whenever a code or a sentence does, and every LLM answer records the version it was given.

Search it. `--out` is the review folder: everything about this review is written there, so keep it outside the repository. `--source gscholar_pop` limits the search to the two exports; leave it out to also search OpenAlex, Semantic Scholar and arXiv online.

```bash
papervisor search --protocol examples/protocol.example.yaml --out ~/reviews/contact_center --source gscholar_pop
```

The output ends with what each query returned:

```text
gscholar_pop     q1           17 of 18  (1 row outside the protocol's years 2015-2025 left out)
gscholar_pop     q2           16 of 17  (1 row outside the protocol's years 2015-2025 left out)
```

Merge the results into one corpus. The two queries found some of the same papers, and each paper becomes one record:

```bash
papervisor dedupe --protocol examples/protocol.example.yaml --out ~/reviews/contact_center
```

Among its output:

```text
Read 33 records from 1 run(s); merged 6 duplicates.
Corpus: 0 -> 27 records (27 new).
```

The review folder now holds `corpus.jsonl`, with the 27 records, and `prisma.json`, with their PRISMA counts.

## 3. Open the review in the browser

```bash
papervisor web --protocol examples/protocol.example.yaml --out ~/reviews/contact_center --reviewer "A. Reviewer"
```

Open <http://127.0.0.1:5000/>. `--reviewer` is the name stored with each decision you make; without it, decisions are recorded as `web`.

- **One review at a time:** a server shows the review in `--out`. To open another, stop it (Ctrl+C) and start it with that review's `--protocol` and `--out`.
- **Port:** if port 5000 is taken, add `--port 5001`.
- **Your computer only:** the server listens on this computer only, unless `--host` says otherwise.

## 4. The overview

![The overview: 27 records, all to screen, and the PRISMA flow](images/tutorial/01-overview.png)

The top bar has the review's title and six links:

- **Overview:** this page.
- **Records:** every record, with filters and a search box (section 5).
- **To screen:** the records with no decision yet.
- **Protocol:** the protocol as a form, to edit it with a preview before anything is written.
- **Search:** what each query returned, and a button to run the searches, the merge and the seed check from the browser.
- **Search review:** an LLM's suggestions for the search strategy, to accept or reject one by one.

This tutorial uses the first three. The others are described in the web UI reference: [the protocol page](web-ui.md#the-protocol-page), [the search page](web-ui.md#the-search-page) and [the search review page](web-ui.md#the-search-review-page).

- **Header line:** the protocol and its version, the review folder, and the name your decisions are recorded under.
- **Cards:** every record, the records with no decision yet (**To screen**), and the records whose current decision is included, excluded or borderline.
- **PRISMA flow:** the PRISMA 2020 counts, recomputed after every decision.

## 5. Find records

**Records** lists every record, with its current decision. The filters above the table show only the records to screen, included, excluded or borderline.

![The records list](images/tutorial/02-records.png)

The search box matches words in the title, authors, venue or record id. All the words must appear:

![Searching for "routing"](images/tutorial/03-search.png)

## 6. Read a record

Click a title to open the record:

![A record before any decision](images/tutorial/04-record.png)

- **Record id:** papervisor's permanent name for the record, here `doi:` and its DOI. It stays the same when you search again or snowball, so your decisions stay with the right paper.
- **Links:** the DOI, the publisher's page and, when a source knows one, an open-access PDF.
- **Found by:** which source and query found it; here both queries did.
- **Abstract**, then **Full text** and **Decision**, described below.

## 7. Decide at title/abstract

Under **Decision**, the **Title/abstract** form has:

- **Criterion:** the code of the inclusion or exclusion criterion that applies, such as `IC1` or `EC2`. PRISMA counts exclusions per criterion, so use the same codes throughout. An exclusion without a criterion is still saved, with a warning, and the record stays open so you can add one.
- **Reason:** a note in your own words. It is optional.
- **then next to screen:** when ticked, the next record with no decision opens after you decide.
- **Include**, **Exclude** or **Borderline:** records the decision. Use borderline when the title and abstract are not enough, and the full text will tell.

With *then next to screen* unticked, the record stays open and shows the decision, who made it, when, and the history:

![The record after an include at title/abstract](images/tutorial/05-decided.png)

With it ticked, the next record to screen opens, and the message at the top names the record you just decided, and the decision:

![After a decision, the next record to screen opens](images/tutorial/06-next.png)

- **Changing a decision:** decide again. The new decision becomes the current one, and the old one stays in the history.
- **"(person)":** marks a person's decision. Every decision made in the browser is one; decisions imported from a tool, such as an LLM, are not, unless the file says so (see [Who does what](#who-does-what-people-rules-and-llms)).
- **Repeating a decision:** deciding the same thing twice changes nothing; the message says "Already recorded".
- **Moving between records:** use **Next to screen →** above the title.

The **Full text** stage says "Full-text decisions open once the record's full text is in the corpus": it waits for the PDF.

## 8. Add the full text

The **Full text** section offers three ways to get a record's PDF:

- **Find and download:** papervisor looks for an open-access copy (the record's open-access link, arXiv, then lookups by DOI) and downloads it. This needs internet access.
- **Download from link:** paste a link to the PDF, for example one your library gives you.
- **Upload PDF:** choose a PDF on your computer.

**In the example review, only the upload works.** Its records are not open access, and several of their DOIs are made up, so **Find and download** ends with a message such as `No PDF found (1 link tried): https://onlinelibrary.wiley.com/...: HTTP 403`. That is the message you would see for a paywalled paper in your own review. To go on, upload [examples/fulltext/stand-in.pdf](../examples/fulltext/stand-in.pdf). It is a two-page placeholder, not the text of any real paper, and you can use it for any record of the example.

papervisor keeps the PDF in the review folder (`fulltext/`), extracts its text, and shows **PDF and text**, with links to open each. In the screenshot, a stand-in PDF was uploaded:

![The record with its full text uploaded](images/tutorial/07-fulltext.png)

To get the full texts of many records at once, run `papervisor fulltext` (see [Beyond the browser](#12-beyond-the-browser)). It fetches every record included or borderline at title/abstract.

## 9. Decide at full text

With the PDF in place, the **Full text** form opens. It works like the title/abstract one, except that its tick box, *then next awaiting a full-text decision*, opens the next record included or borderline at title/abstract that has its full text and no full-text decision yet. Records still waiting for their full text are skipped. In the example, unless you uploaded the stand-in PDF to other records too, no other record has its full text yet, so the page stays on this record and says how many records still need theirs:

![The record included at full text, with both decisions in its history](images/tutorial/08-fulltext-decided.png)

The history now lists both decisions. A record's current decision is the one at the furthest stage it reached, here full text.

## 10. Follow your progress

After a few more decisions, the **Included** filter shows each record with the stage of its decision:

![Records included, and at which stage](images/tutorial/09-included.png)

**To screen** lists only the records with no decision at all. Records included at title/abstract that still need a full-text decision are under **Included**, marked *Title/abstract*.

The overview counts it all:

![The overview after screening a few records](images/tutorial/10-overview-after.png)

Here:

- **Screening (title/abstract):** 2 records excluded, both for `EC2`, 1 borderline, and 22 awaiting a decision.
- **Eligibility (full text):** 3 full texts sought (the 2 includes and the borderline), 1 assessed, 2 awaiting a decision.
- **Included:** 1 study.

## 11. Export the included papers

When you write up the review, you need the papers you included as references. In another terminal, with the environment active (the server can stay up), run:

```bash
papervisor export --protocol examples/protocol.example.yaml --out ~/reviews/contact_center --to ~/reviews/contact_center/included.bib
```

```text
Exported 27 records: corpus.csv, prisma.json
Wrote 1 records included at full text: /home/you/reviews/contact_center/included.bib
```

The file holds one BibTeX entry per paper included at full text. If the paper you included is the one below, it reads (the abstract is shortened here):

```bibtex
@article{li2018predicting,
  title = {Predicting call center performance with machine learning},
  author = {S Li and Q Wang and G Koole},
  year = {2018},
  journal = {INFORMS International Conference on Service Science},
  doi = {10.1007/978-3-030-04726-9_19},
  url = {https://link.springer.com/chapter/10.1007/978-3-030-04726-9_19},
  abstract = {This paper presents a machine learning approach to ...},
}
```

- **For a reference manager:** end the file name in `.ris` instead of `.bib`, and import the file into Zotero, EndNote or Mendeley.
- **Which papers:** those included at full text. Add `--set passed-title-abstract` for every paper included or borderline at title/abstract, or `--set all` for the whole corpus.
- **Nothing included at full text yet:** the file is written empty, and the command says "No record is included at full text yet".
- **Only what the record holds:** a field the sources did not give, such as a DOI, is left out. Volume and pages are never written.
- **Entry type:** a paper with a venue is written as `@article`, as this conference paper is. Correct such entries in your reference manager.
- **The key:** `li2018predicting` is the first author's last name, the year and the first word of the title. A paper keeps its key every time you export, so the citations in your manuscript keep working.

See [A reference list: BibTeX and RIS](corpus-and-screening.md#a-reference-list-bibtex-and-ris) for the details.

## 12. Beyond the browser

The browser and the commands work on the same files, `corpus.jsonl` and `prisma.json`, so you can mix them. A command run while the server is up shows in the browser on the next page you open; reload a page that was already open to see it. The reference pages listed in the [README](../README.md#commands) describe each command in full.

| To | Run |
|---|---|
| Fetch the full texts of every record included or borderline | `papervisor fulltext --protocol ... --out ...` (in the example review, every record ends as `not_retrieved`: see [section 8](#8-add-the-full-text)) |
| Find the references and citations of the included records | `papervisor snowball --protocol ... --out ...`, then `papervisor dedupe ...` |
| Open the records in a spreadsheet | `corpus.csv` in the review folder (`papervisor export` rewrites it) |
| Export the included papers as BibTeX or RIS | `papervisor export --protocol ... --out ... --to included.bib` (see [step 11](#11-export-the-included-papers)) |
| Import decisions made elsewhere (a spreadsheet, a script, a colleague) | `papervisor import-decisions --protocol ... --out ... decisions.csv` |
| Print the PRISMA counts | `papervisor prisma --protocol ... --out ...` |

Every decision, from the browser or from a file, keeps its stage, criterion, reason, reviewer, time and source (`web` for the browser) in the record's history.

## Your own review

1. Copy [examples/protocol.example.yaml](../examples/protocol.example.yaml) and write your own sources, synonym blocks and queries. `papervisor protocol queries --protocol your.yaml` shows the exact query each source receives.
2. For Google Scholar, run each query in Publish or Perish, export it as CSV, and point the query's `pop_csv` at the file; or use the `gscholar_serpapi` source with a SerpApi key.
3. Run `search` and `dedupe` into a new review folder, then `web`, as above.

**A project of the older web UI** (under `data/literature_reviews/`): convert it once with `papervisor migrate`. Your old decisions and PDFs come with it. See [Migrating a project of the older web UI](migrating.md#migrating-a-project-of-the-older-web-ui).
