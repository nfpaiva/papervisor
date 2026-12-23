# papervisor

Papervisor is an open-source tool for running a systematic literature review on your own computer. You describe the search in one protocol file; papervisor searches the sources, merges the results into one corpus, fetches full texts, and lets you screen in the browser. It keeps the PRISMA 2020 counts as you go.

Every screening decision is yours. An LLM can review your search strategy and act as a second screener, and it never decides a record.

## What it does

Each step is a command that reads and writes one review folder, so every step can be rerun and audited.

- **Review protocol:** one YAML file describes the search: sources, years, language, blocks of synonyms, queries, seed papers and eligibility criteria.
- **Searches:** OpenAlex, Semantic Scholar and arXiv are searched directly. Google Scholar comes from Publish or Perish exports, or is searched through SerpApi (a paid service with a free tier).
- **Search review:** an LLM reviews the search strategy as an information specialist would (PRESS). You decide each suggestion.
- **Seed check:** does the search find the papers you knew to be relevant? If not, which block or filter ruled them out.
- **Deduplication:** every run merges into one corpus (`corpus.jsonl`), where each work has a stable `record_id`.
- **Snowballing:** the references and citations of included papers and seeds are added to the corpus.
- **Full texts:** PDFs are found and downloaded, or given as a link or a file, and their text is extracted.
- **Screening in the browser:** decide at title/abstract and at full text, with a history of every decision.
- **LLM second screener:** an LLM screens titles and abstracts, then full texts, against the protocol's criteria. Its answers stay hidden until you have decided, and a report gives agreement, Cohen's kappa and recall.
- **Reference list:** the included records as BibTeX or RIS, for a LaTeX bibliography or a reference manager.

## What it does not do

- **Several reviewers:** one person screens, on one computer. There are no accounts and no shared server.
- **Bibliometric analysis:** no citation networks, topic models or impact metrics.
- **Data extraction and synthesis:** the review ends at the list of included papers and the PRISMA counts.

## Installation

Papervisor requires Python 3.12 or later.

```bash
git clone https://github.com/nfpaiva/papervisor.git
cd papervisor
python -m venv .venv && source .venv/bin/activate

pip install .          # the tool
pip install .[llm]     # optional: the LLM features (search review, second screener)
pip install .[dev]     # optional: tests and code quality tools
```

The LLM features call Anthropic's Claude, are paid per use, and need an API key. Every one of them has a `--dry-run` that shows what would be sent and a rough cost, and sends nothing.

## Quick start

1. **Write a protocol:** copy [examples/protocol.example.yaml](examples/protocol.example.yaml) and set your sources, blocks and queries. Check it with `papervisor protocol validate --protocol protocol.yaml`.
2. **Search:** `papervisor search --protocol protocol.yaml --out ~/reviews/my_review`. For Google Scholar, export each query from Publish or Perish as CSV and point the query's `pop_csv` at the file, or add the `gscholar_serpapi` source and set `SERPAPI_API_KEY`.
3. **Build the corpus:** `papervisor dedupe --protocol protocol.yaml --out ~/reviews/my_review`.
4. **Screen in the browser:** `papervisor web --protocol protocol.yaml --out ~/reviews/my_review`, then open http://127.0.0.1:5000/.
5. **Get full texts and snowball:** `papervisor fulltext` and `papervisor snowball`, then screen the new records.

Keep the review folder (`--out`) outside the repository. You can also run `papervisor web` alone and start a review from the browser.

## Tutorials

- **[Screen a review in the browser](docs/tutorial.md):** a small example review from the first command to the PRISMA counts, with screenshots. About 15 minutes, no internet access needed.
- **[Try the LLM second screener on a real review](docs/tutorial-llm-screener.md):** from writing the criteria to reading kappa and recall, for titles and abstracts and then for full texts.

## Commands

Every command takes `--help`. The reference pages describe each one in full.

| Command | What it does | Reference |
|---|---|---|
| `papervisor protocol validate`, `queries` | Check a protocol; show the query each source receives | [Protocols and searches](docs/protocol-and-search.md#review-protocols) |
| `papervisor protocol edit`, `count-terms` | Change a protocol with a preview; count a block's terms | [Changing a protocol](docs/protocol-and-search.md#changing-a-protocol) |
| `papervisor protocol review`, `review-apply`, `review-summary` | Have an LLM review the search; apply what you accepted | [Reviewing the search strategy](docs/protocol-and-search.md#reviewing-the-search-strategy) |
| `papervisor search`, `search-status` | Run the searches; show what each query returned | [Running the searches](docs/protocol-and-search.md#running-the-searches) |
| `papervisor protocol check-seeds` | Check that the search finds the papers you know | [Checking the search](docs/protocol-and-search.md#checking-the-search-against-known-papers) |
| `papervisor dedupe` | Merge every run into `corpus.jsonl` | [Building the corpus](docs/corpus-and-screening.md#building-the-corpus) |
| `papervisor import-decisions`, `export`, `prisma` | Bring decisions in; write `corpus.csv`, BibTeX or RIS; count for PRISMA | [Decisions and PRISMA counts](docs/corpus-and-screening.md#screening-decisions-and-prisma-counts) |
| `papervisor snowball` | Follow references and citations of included records | [Snowballing](docs/corpus-and-screening.md#snowballing) |
| `papervisor fulltext` | Download PDFs and extract their text | [Full texts](docs/corpus-and-screening.md#full-texts) |
| `papervisor screen`, `screen-report` | An LLM as second screener; agreement with your decisions | [The LLM second screener](docs/llm-screener.md) |
| `papervisor web` | The review in the browser | [The web UI](docs/web-ui.md) |
| `papervisor migrate` | Convert a project of the older web UI, once | [Migrating](docs/migrating.md) |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow, the tests and the code quality checks that CI runs.

## License

See [LICENSE](LICENSE).
