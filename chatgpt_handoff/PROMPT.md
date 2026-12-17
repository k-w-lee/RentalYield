# ChatGPT diagnosis prompt — empty Best Projects ranking

Please act as a senior data-quality and Python reviewer. Diagnose this issue and give a concrete recommendation, using the attached files. Do not assume facts that are not in the files; say what additional data you would need if something is unclear.

## Situation

- Project: RentalYield v3.1.1. Code commit: `9224804`, plus two uncommitted performance-only fixes (memoized text classification in `reference_engine.py`; an openpyxl row-index fix in `excel_export.py`).
- Release status: **`FULL_REFRESH_PARTIAL`**. A partial sale acquisition completed (30,029 `sale_listings`), but the rent, detail and reference phases did not finish because the portal started returning persistent HTTP 403 responses. The release report explains the history.
- The last command was `DEEPSEEK_API_KEY= .venv/bin/python backend/scraper.py --rescore-only` (offline; no network; no paid AI). It completed and generated a new run `20261216T183238Z-021cc364` with `mode=RESCORE_ONLY` and `evidence_coverage=CALCULATION_ONLY`.
- `run_metadata.json` reports: **0 scored listings**, **0 default-shortlist eligible**, **0 ranked projects**, **0 ranked segments**, **29,588 opportunity-watchlist rows** and **6,103 suspicious rows**. Its `evidence_states` say `rent_estimate_eligible=0`, `investment_data_eligible=0` and `project_rank_eligible=0`.
- `output/best_project_ranking.csv` has **1,690 project/segment rows**, but every `Rank` is blank, every `Ranking Status` is `UNRANKED`, every `Ranking Confidence` is `INSUFFICIENT_EVIDENCE`, every `Unique Qualified Sale Units` is `0`, and every `Qualification Reasons` is `no_project_rank_eligible_sale_units`. `top_shortlist.csv` has a header but 0 data rows.
- The user is frustrated: “then no use at all for the list!”

## What I need from you

1. **Verdict:** Is the all-unranked Best Projects output expected from the current gates, or is it a bug/regression? Cite the exact source conditions and files.
2. **Root cause:** Explain the blocking evidence gaps in plain language. Separate (a) missing real-world evidence that needs a network collection, (b) possible code/config defects that could be fixed offline, and (c) artifacts of the database recovery described in the release report.
3. **Blank columns:** Explain why so many rows and columns are blank, and whether `best_project_ranking.csv` should be described as a ranking or as a diagnostic/segment audit list.
4. **Recommendation:** Give the smallest responsible path to a useful qualified shortlist, in priority order. Include exact code paths/config keys or commands to try, expected prerequisites, and how to verify the fix. If an offline “research queue” is reasonable as a stopgap, state how it should be labelled and what it cannot prove. Do not recommend simply lowering thresholds.
5. **Code/data risks:** Check the qualification and rescore path for correctness risks relevant to this result (for example evidence state, rent matching classification, reference gating, qualification ordering, history handling, recovery-related row gaps). Point to evidence; say what extra information you need if inconclusive.
6. **If relevant:** Comment on whether the earlier pilot result (one shortlisted unit) versus this empty production result is plausible, and what data explains the difference.

## Constraints

- Do not propose relaxing quality gates, fabricating rent/detail/reference evidence, or presenting unqualified rows as an investment shortlist.
- Do not suggest bypassing portal HTTP 403/access restrictions. Do not propose paid-AI calls.
- Keep the release status `FULL_REFRESH_PARTIAL` unless a real network collection completes the reference and rent phases.
- Use the attached files only. State uncertainty rather than guessing.

## Suggested answer format

- **Verdict:** one to three sentences.
- **Is this expected?** yes / no / conditional, with reasoning.
- **Root-cause evidence:** bullet list with file/line/metric citations.
- **What is usable today** (if anything).
- **Recommended next steps:** prioritized and specific.
- **Bugs or risks to verify.**
- **What additional evidence would change your answer.**

## Files in this pack

- `DIAGNOSTIC_SNAPSHOT.md` — compact facts, counts and code locations.
- `METRICS.json` — machine-readable counts derived from the outputs and databases.
- `release_report.md` — full v3.1.1 release report, including the partial full-refresh history and the `market_history.db` recovery note.
- `run_metadata.json` — the final rescore run metadata.
- `config.yaml` — thresholds and configuration.
- `source/` — copies of all 23 top-level backend Python modules. Start with `evidence.py`, `project_ranking.py`, `reference_engine.py`, `v3_pipeline.py`, `rent_proxy.py`, and `scraper.py`.
- `samples/` — selected-column CSV extracts from the ranking, integrity and rental audits.
