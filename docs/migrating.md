# Migrating a project of the older web UI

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
> See [CONTRIBUTING.md](../CONTRIBUTING.md) for details on how to participate, the contribution workflow, and our CI/code quality process.
