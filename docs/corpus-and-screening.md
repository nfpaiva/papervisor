# The corpus, decisions and full texts

Reference for merging search runs into one corpus, recording screening decisions, the PRISMA counts, snowballing and getting full texts.

## Building the corpus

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

## Screening decisions and PRISMA counts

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
- **Identification:** the records each source returned (a record counts once for every query that found it), the duplicates removed, and the records added by snowballing.
- **Screening:** title/abstract screening, with exclusions per criterion, borderline records, and records awaiting a decision.
- **Eligibility:** full texts sought, not retrieved and assessed, with exclusions per criterion.
- **Included:** studies included.

`papervisor export` rewrites `corpus.csv` after another tool has edited `corpus.jsonl`. It also flags invalid screening values (exit status 1) and, with `--to`, writes a copy elsewhere.

### A reference list: BibTeX and RIS

```bash
# The records you included at full text, for a LaTeX bibliography or a reference manager
papervisor export --protocol path/to/protocol.yaml --out ~/reviews/my_review --to included.bib
papervisor export --protocol path/to/protocol.yaml --out ~/reviews/my_review --to included.ris
```

The extension given to `--to` chooses the format: `.bib` for BibTeX, `.ris` for Zotero, EndNote and Mendeley, `.csv`, or JSON lines for anything else.

- **Which records:** `--set` chooses. `included` is those included at full text, the default for `.bib` and `.ris`. `passed-title-abstract` is those included or borderline at title/abstract. `all` is the whole corpus, the default for `.csv` and JSON lines. If no record is in the set yet, the file is written empty and the command says so.
- **Fields:** title, authors, year, venue, DOI, link and abstract, as the record holds them. A missing field is left out. Volume, issue and pages are not in the corpus, so they are not written.
- **Entry type:** a record says little about its type. A preprint is `@misc` (RIS `UNPB`), a record with a venue `@article` (`JOUR`), anything else `@misc` (`GEN`). A conference paper therefore comes out as an article; correct it in your reference manager.
- **BibTeX keys:** first author's last name, year and first word of the title, such as `doe2024routing`. A record keeps its key at every export. If two records would share one, the record with the lowest `record_id` keeps it and the other gets four more characters.

## Snowballing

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
- **Progress:** the run prints a line to stderr for each lookup and expansion, and, as `search` does, one for every request retried after HTTP 429, a server error or a timeout, with the wait. Without `SEMANTIC_SCHOLAR_API_KEY`, Semantic Scholar often throttles requests: a request can take a few minutes of retries before it succeeds or gives up.

```text
forward  10.1007/978-3-030-04726-9_19 on semantic_scholar
  semantic_scholar: HTTP 429, retrying in 5 s
  semantic_scholar: HTTP 429, retrying in 10 s
```

## Full texts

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
