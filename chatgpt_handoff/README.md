# ChatGPT handoff — empty Best Projects diagnosis

## How to use

1. Open a new ChatGPT conversation.
2. Attach `chatgpt_handoff.zip` (or all files in this folder).
3. Paste the contents of `PROMPT.md`.

If the zip cannot be opened by ChatGPT, attach the individual files from this folder. The prompt is self-contained and lists them.

## Contents

| File | Purpose |
|---|---|
| `PROMPT.md` | Copy-paste prompt for ChatGPT |
| `DIAGNOSTIC_SNAPSHOT.md` | Compact facts, gate counts and source-code locations |
| `METRICS.json` | Machine-readable counts from the output audits, metadata and databases |
| `release_report.md` | Copy of `docs/V3_1_1_RELEASE_REPORT.md` |
| `run_metadata.json` | Copy of `output/run_metadata.json` from the final rescore |
| `config.yaml` | Copy of `backend/config.yaml` (thresholds) |
| `source/` | All 23 top-level backend Python modules. Start with `evidence.py`, `project_ranking.py`, `reference_engine.py`, `v3_pipeline.py`, `rent_proxy.py`, and `scraper.py`. |
| `samples/best_project_ranking.selected_sample.csv` | 12 representative Best Projects rows, selected columns |
| `samples/data_integrity.selected_sample.csv` | 9 representative rows incl. Sunway/TRX and outliers |
| `samples/rental_match_audit.selected_sample.csv` | Selected rent-match rows showing no qualified rent |

## Intentionally excluded (too large / not useful for review)

- Full `output/*.csv` files (the largest are hundreds of MB) and `output/rental_yield_v3.xlsx`
- Production databases (`scrape_state.db`, `rent_cache.db`, `market_history.db`)
- Logs and recovery dumps

The counts and selected rows that matter are in `METRICS.json`, `DIAGNOSTIC_SNAPSHOT.md`, and `samples/`.

## Suggested ChatGPT response focus

The main question is whether the empty ranking is a deliberate result of evidence gates or a defect, followed by the smallest responsible next step to get a qualified shortlist. The prompt asks ChatGPT to cite files/lines and avoid recommending threshold relaxation or portal-access bypass.
