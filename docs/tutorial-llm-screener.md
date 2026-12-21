# Tutorial: try the LLM second screener on a real review

This tutorial takes a review you already have and adds an LLM as a second screener, first of its titles and abstracts, then of its full texts. You will:

1. write the review's criteria in the protocol;
2. let the LLM screen every record;
3. screen the same records yourself, without seeing its answers;
4. look again at the records where the two of you disagree;
5. read how well you agreed: percent agreement, Cohen's kappa and recall;
6. do the same at full text, where the LLM quotes the passages it relied on.

The LLM never decides a record. Its answers sit next to your decisions, and the PRISMA counts use only yours.

**What it costs:** the LLM makes one paid API call per record. For a review of 168 records with short abstracts, the estimate is under $2 with the default model. Full texts cost more per record, about 10 cents each: around $6 for 55 papers. Your own screening is the long part: plan on an hour or two for a few hundred titles and abstracts.

Steps 1 to 9 cover titles and abstracts and stand on their own. Steps 10 to 14 add the full texts.

## Before you start

You need:

- **A review folder with a corpus.** That is the folder you gave as `--out` to `papervisor search` and `papervisor dedupe`, or to `papervisor migrate`. It holds `corpus.jsonl`.
- **The review's protocol file.**
- **papervisor with the `llm` extra:** `pip install -e .[llm]` in the repository's environment.
- **An Anthropic API key**, from the [Anthropic Console](https://console.anthropic.com/).

The commands below use two shell variables, so you can copy them as they are. Set them once per terminal, with your own paths:

```bash
PROTOCOL=~/reviews/my_review/protocol.yaml
REVIEW=~/reviews/my_review
```

Check that the folder is the right one:

```bash
wc -l < $REVIEW/corpus.jsonl    # the number of records in the review
```

## 1. Write the criteria

The LLM screens against the criteria in your protocol, and so do you: an exclusion in the browser names one of them. Open the protocol in your editor and add a `criteria` block at the top level, next to `sources` and `queries`. You can also write them on the Protocol page of `papervisor web`.

```yaml
criteria:
  include:
    IC1: Uses AI or machine learning to support decisions in a contact center
    IC2: Reports an implementation, an experiment or a case study
  exclude:
    EC1: Not about contact centers or customer service operations
    EC2: No AI or machine learning method
    EC3: An opinion piece, editorial or position paper without evaluation
```

- **Codes:** inclusion criteria are `IC1`, `IC2`..., and exclusion criteria are `EC1`, `EC2`...
- **One sentence each:** write each criterion so that someone outside the project could apply it. The LLM reads exactly this text and nothing else about your review.
- **At least one exclusion criterion:** every exclusion has to name one.
- **Settle the wording now:** if you change it later, the answers the LLM gave against the old wording are left out of the agreement figures, and `papervisor screen` asks again for those records.

## 2. Give papervisor your API key

Set the key in the terminal where you will run the commands:

```bash
export ANTHROPIC_API_KEY=sk-ant-...
```

Don't put the key in the protocol or in any file of the repository. If you use Anthropic's `ant` command, `ant auth login` works in place of the key.

## 3. See what would be sent

```bash
papervisor screen --protocol $PROTOCOL --out $REVIEW --dry-run
```

Nothing is sent and nothing is written. The output shows:

- **The count:** `Records to screen: 168 of 168 (0 already answered by this model)`.
- **The instruction:** the text every request starts with, with your criteria in it. Read your criteria once more here, as the LLM will.
- **The first record:** its title, year, venue and abstract. At this stage that is all the LLM gets for a record, never a full text.
- **A rough cost:** `Rough estimate: 85,731 input and 67,200 output tokens, about $1.69 (assuming 400 output tokens a record).`

If you see `Error: the protocol has no 'criteria'`, the block from step 1 is missing or is not at the top level of the file.

## 4. Try 20 records

```bash
papervisor screen --protocol $PROTOCOL --out $REVIEW --limit 20
```

The run ends with a summary like this (your numbers will differ):

```text
Screened 20 of 20 records (6 include, 9 exclude, 5 borderline); 0 errors. 0 were answered before.
Tokens: 10,412 input, 3,870 output.
Answers: 'llm_screen' in corpus.jsonl (never a decision).
Run: /home/you/reviews/my_review/runs/20261218T140502Z/responses.jsonl
```

Check two things before you go on:

- **Errors:** `0 errors` is what you want. If there are some, the first ones are listed. An error about signing in or the API key means step 2 didn't take effect in this terminal.
- **The split:** if nearly everything is `borderline`, your criteria are probably too vague for a title and an abstract to settle. Reword them now, while only 20 records are affected.

Don't open the answers themselves yet. You are about to screen these records, and your decisions should not depend on the LLM's.

## 5. Screen the rest

```bash
papervisor screen --protocol $PROTOCOL --out $REVIEW
```

- **It skips the 20** it already answered.
- **It can be stopped:** Ctrl-C keeps the answers received so far, and the same command carries on later.
- **Errors are retried:** run the same command again and only the records with errors are asked about.

## 6. Screen the same records yourself

```bash
papervisor web --protocol $PROTOCOL --out $REVIEW --reviewer "Your Name"
```

Open http://127.0.0.1:5000/ and screen from the **To screen** list, as described under [Screening in the browser](web-ui.md#screening-in-the-browser).

- **Screening is blind:** a record's page says "The LLM has screened this record; its answer shows once you decide." You see its answer only after you save your own decision at that stage.
- **Don't pass `--show-llm`:** it shows the answers before you decide, and the agreement figures would then measure nothing.
- **Your first decision is the one compared:** kappa and agreement use the first decision you save on each record, so decide as carefully as you would without a second screener.
- **Screen every record:** agreement is computed over the records both of you screened. You can stop and continue another day; your decisions are saved as you make them.

Steps 5 and 6 can be done in either order, since neither screener sees the other's answer.

## 7. Look at the disagreements

When you have screened everything, open the **Person and LLM disagree** list on the records page. It holds the records where one of you excluded and the other did not. Include and borderline count as the same side.

Open each record and read the LLM's reason, shown next to your decision.

- **You excluded, the LLM did not:** these are the records the second screener is there for. If its reason convinces you, change your decision.
- **The LLM excluded, you did not:** each one is a paper the LLM would have lost. Keep your decision, and note what misled it: this is what recall measures.

Changing a decision here is fine. The report counts changed decisions apart, and they don't raise the agreement figures.

## 8. Get the report

```bash
papervisor screen-report --protocol $PROTOCOL --out $REVIEW
```

It prints the main figures and the path of the full report (your numbers will differ):

```text
Title/abstract: 168 LLM answers; 168 screened by you too.
Agreement 141/168; Cohen's kappa 0.66; disagreements: 27.
Recall: the LLM let 52 of your 55 includes through.
Report: /home/you/reviews/my_review/reviews/screening_report_2026-12-18.md
```

The report file adds the 3×3 table of your decisions against the LLM's, and ends with a draft paragraph for your methods section.

## 9. Read the figures

- **Recall** is the figure to watch. It is the share of the records you include that the LLM also let through, as include or borderline. A record you include and the LLM excluded is one it would have lost. While the LLM only adds a check, you lose nothing, since you screened those records yourself. Recall matters if you ever consider letting the LLM screen records alone.
- **Cohen's kappa** is agreement corrected for the agreement two screeners would reach by chance. By the usual reading (Landis and Koch), 0.41 to 0.60 is moderate, 0.61 to 0.80 substantial, and above 0.80 almost perfect.
- **Percent agreement** looks high whenever most records are excluded, because both screeners agree on the many obvious exclusions. Report it with kappa, not instead of it.
- **Low kappa:** read the disagreements before blaming the model. They usually point to a criterion that two readers understand differently, and fixing its wording helps every screener.
- **Short abstracts:** records imported from Google Scholar carry a snippet of a few lines, not the abstract. Both screeners then judge from little text, so expect more borderline answers and a lower kappa than with full abstracts.

## 10. Get the full texts, with their pages marked

The rest of the tutorial repeats the exercise on the full texts of the records you did not exclude. If you only wanted titles and abstracts, you are done.

```bash
papervisor fulltext --protocol $PROTOCOL --out $REVIEW
```

This looks for an open access PDF of each record you included or marked borderline, downloads it and extracts its text. For a paper it cannot find, give a link or upload the file on the record's page in the browser (see [Full texts](corpus-and-screening.md#full-texts)).

If your review already had full texts, extract them again once:

```bash
papervisor fulltext --protocol $PROTOCOL --out $REVIEW --reextract
```

It downloads nothing. It marks where each page starts in the text, which the LLM needs to say what page a quote is on. A text extracted by an older papervisor has no page marks and is not screened.

## 11. See what would be sent, and check the licences

```bash
papervisor screen --protocol $PROTOCOL --out $REVIEW --stage full_text --dry-run
```

Nothing is sent. The output shows (your numbers will differ):

```text
Records to screen: 55 of 55 (0 already answered by this model)
Not screened, too long, even without references and appendices: 1
  doi:10.1000/a.very.long.report
...
Rough estimate: 1,184,456 input and 55,000 output tokens, about $5.84 (assuming 1000 output tokens a record).
To send them: full texts are sent to an online model only with --allow-remote-fulltext: a publisher's licence may not allow it, even for a paper you may read.
Nothing was sent (dry run).
```

- **Which records:** those with an extracted text that you did not exclude at title/abstract.
- **Not screened:** records the LLM cannot be sent are listed with the reason: no extracted text (no PDF, or a scan), a text without page marks, or a text that is too long. They are never excluded; you screen them alone.
- **What is sent:** the title, year and venue, then the whole extracted text with a `[[page N]]` line where each page starts. The dry run prints the start of the first one.
- **Long papers:** a text over 400,000 characters is sent without its references and appendices. If it is still too long, it is not screened.

**Before you go on, decide whether you may send these papers.** A full text goes to Anthropic's servers. A publisher's licence may forbid that even for a paper your library gives you access to. papervisor does not check licences: the next command sends every text listed, and `--allow-remote-fulltext` is you saying that you checked.

## 12. Let the LLM screen the full texts

```bash
papervisor screen --protocol $PROTOCOL --out $REVIEW --stage full_text --allow-remote-fulltext --limit 5
papervisor screen --protocol $PROTOCOL --out $REVIEW --stage full_text --allow-remote-fulltext
```

As before, try a few first, then the rest; the second command skips the 5. Without `--allow-remote-fulltext` the command stops with an error and sends nothing.

The summary has one more line when something needs your attention:

```text
Screened 55 of 55 records (31 include, 15 exclude, 9 borderline); 0 errors. 0 were answered before.
Flagged: 3 answers have a quote that is not in the text, is on another page, or is missing. Read them with care.
```

- **Quotes:** for an exclusion the LLM must quote the passage that shows the criterion applies. For an inclusion it must quote a passage for each inclusion criterion the paper meets. Each quote names its page.
- **The check:** papervisor looks for every quote in the text it sent. A quote that is not there, or is on another page, flags the answer. A flagged answer is kept as it is; the flag tells you not to take its evidence on trust.

## 13. Screen the full texts yourself, then read the quotes

Start `papervisor web` as in step 6 and decide each record at **Full text** on its page, reading the PDF. Screening is blind here too: the LLM's answer shows only once you have saved your full-text decision.

After you decide, the record's page shows the LLM's decision and, for each quote:

- **the passage**, with the criterion it supports and its page;
- **"open the PDF there"**, a link to that page of the PDF;
- **"found in the text"**, or in red what is wrong with it, such as "not found in the text".

A flagged answer starts with "Check this answer". The **Person and LLM disagree** list now also holds the records where you disagree at full text. Go through them as in step 7. The quotes make this quick: open the PDF at the page and read the passage in its context.

## 14. Get the full-text report

```bash
papervisor screen-report --protocol $PROTOCOL --out $REVIEW --stage full_text
```

It prints, with your own numbers:

```text
Full text: 55 LLM answers; 55 screened by you too.
Agreement 49/55; Cohen's kappa 0.77; disagreements: 6.
Recall: the LLM let 30 of your 31 includes through.
Report: /home/you/reviews/my_review/reviews/screening_report_2026-12-20.md
```

Read the figures as in step 9. The report also says how many answers were flagged, how many texts were sent without their references, and which records the LLM could not screen. Its methods paragraph states them.

- **Fewer records, wider margins:** with 55 records, one more disagreement moves kappa visibly. Report the counts with it.
- **Tables and figures:** text extraction often loses them, so the LLM can miss evidence that is only in a table. The methods paragraph says so; keep that sentence.

## Afterwards: the reference list

Once you have decided at full text, the papers you included can be written as references:

```bash
papervisor export --protocol $PROTOCOL --out $REVIEW --to $REVIEW/included.bib    # BibTeX
papervisor export --protocol $PROTOCOL --out $REVIEW --to $REVIEW/included.ris    # Zotero, EndNote, Mendeley
```

Only your decisions count here: a paper the LLM included and you excluded is not in the file. See [A reference list: BibTeX and RIS](corpus-and-screening.md#a-reference-list-bibtex-and-ris).

## Where everything is kept

| What | Where in the review folder |
|---|---|
| The LLM's answers | the `llm_screen` field of each record in `corpus.jsonl`: `title_abstract` and `full_text` |
| The quotes, and whether each was found | `quotes` and `flags` under `llm_screen.full_text` |
| The PDFs and their extracted texts | `fulltext/` |
| Your decisions and their history | `screen_decision` and `screening_history` in `corpus.jsonl` |
| What was sent and received, per record | `runs/{timestamp}/responses.jsonl` (a full text is named by its path, not copied) |
| The agreement report | `reviews/screening_report_{date}.md` |
| The included papers as references | wherever `papervisor export --to` writes them |

The reference describes every option of `papervisor screen` and `papervisor screen-report`, for [titles and abstracts](llm-screener.md#an-llm-as-second-screener) and for [full texts](llm-screener.md#an-llm-as-second-screener-of-full-texts).
