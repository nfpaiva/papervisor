# The LLM second screener

Reference for `papervisor screen` and `papervisor screen-report`. To try it step by step on a review you already have, follow the [tutorial](tutorial-llm-screener.md).

## An LLM as second screener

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

Many reviews have two people screen every record and settle their disagreements. Here one of the two is an LLM, so it adds a check instead of replacing a person: it can catch records excluded too quickly, and it never decides a record. This follows the 2025 position of Cochrane, the Campbell Collaboration, JBI and CEE on AI in evidence synthesis: the reviewers stay accountable for every decision and report the tool's use.

- **Criteria:** list the inclusion and exclusion criteria under `criteria` in the protocol, each a code (`IC1`, `EC2`...) and one sentence (see [the example](../examples/protocol.example.yaml)). The LLM screens against that text, and every answer records its `criteria_version`, which changes whenever the wording does.
- **What it answers:** for each record, `include`, `exclude` (naming the exclusion criterion) or `borderline`, with a short reason. It is told to answer `borderline` when unsure, since a wrong exclusion is the costly error. An answer that names no valid criterion is an error, kept in the run and retried by the next run.
- **Where it goes:** into the record's `llm_screen` field, never into the decisions. PRISMA, `screen_decision` and the browser's "To screen" list show only your decisions.
- **What is sent:** each record's title, year, venue and abstract, with the criteria and a fixed instruction. Never a full text, unless you ask for the full-text stage (see [below](#an-llm-as-second-screener-of-full-texts)).
- **What is kept:** a `runs/{timestamp}/` folder (`kind: llm_screening`) with the model, the effort, the prompt and criteria versions, and `responses.jsonl`: per record, the text sent and the answer as received. A rerun can give other answers, so this file is the record.
- **Model and access:** Anthropic's Claude, `claude-opus-5-5` at effort `low` by default (`--model`, `--effort`). Install the `llm` extra and sign in with `ant auth login`, or set `ANTHROPIC_API_KEY`. Each record is a paid API call: `--dry-run` estimates the cost first. `--workers` (default 4) sets how many records are asked about at once.
- **Reruns:** a record is skipped when the same model already answered it from the same text: the same prompt, criteria and record. A record whose text changed (say an abstract found by a later search) is asked again; `--redo` asks for every record. Ctrl-C stops a run: requests not yet sent are dropped, and the answers to those already sent are kept.
- **Reading its answers:** in the browser (`papervisor web`), screening is blind. A record's page says the LLM has answered, but shows the answer only once you have decided at that stage, so it cannot sway you. The "Person and LLM disagree" list then gathers the records where one of you excluded and the other did not (include and borderline count as the same side), for you to look at again; change your decision there if you agree with the LLM. `papervisor web --show-llm` shows the answers at once, for a review that chooses not to screen blind.
- **Reporting it:** `papervisor screen-report` compares the records both of you screened, with include and borderline counted as one side and exclude as the other. It gives percent agreement, Cohen's kappa and the 3×3 table, all on your *first* decision at each stage: made before the LLM's answer was shown, it is your independent judgement, so decisions you change after looking at the disagreements do not inflate the agreement (the report counts them apart). Recall uses your current decisions: of the records you include, how many the LLM let through (and, once you have full-text decisions, how many of your full-text includes it let through at title/abstract). Recall is the figure to watch, since a record the LLM would have excluded is one it would have lost. Answers given against an earlier wording of the criteria are left out of every figure and counted apart; `papervisor screen` asks again for them. It writes `reviews/screening_report_{date}.md` in the review folder, ending with a draft paragraph for your methods section: model, effort, prompt and criteria versions, dates, records screened and the figures. The overview page in the browser shows agreement and recall as you go. `--stage full_text` reports at full text instead.

### An LLM as second screener of full texts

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
