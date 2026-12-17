# RentalYield v3.1.1 — diagnostic snapshot

Prepared 2026-12-17 (Asia/Kuala_Lumpur). Values come from the current `output/` files, `run_metadata.json`, and the three production SQLite databases (`scrape_state.db`, `rent_cache.db`, `market_history.db`).

## Symptom

- `output/best_project_ranking.csv`: **1,690 rows**, 85 columns. Every row has blank `Rank`, `Ranking Status=UNRANKED`, `Ranking Category=INSUFFICIENT_EVIDENCE`, `Ranking Confidence=INSUFFICIENT_EVIDENCE`, `Ranking Basis=UNQUALIFIED`, `Unique Qualified Sale Units=0`, `Active Detail Confirmed Units=0`, and `Qualification Reasons=no_project_rank_eligible_sale_units`. All `Project Investment Score` values are blank.
- `output/project_segment_ranking.csv`: also 1,690 rows, all `Segment Rank` blank with the same reason.
- `output/top_shortlist.csv`: header only, **0 data rows**.
- `run_metadata.json` (`v3`): `project_rows=1690`, `project_ranked=0`, `project_provisional=0`, `segment_ranked=0`, `accepted_price_corrections=0`.

## Latest run

- `run_id`: `20261216T183238Z-021cc364`
- `snapshot_date`: 2026-12-17
- `started_at` / `completed_at`: 2026-12-16T18:32:38Z / 2026-12-16T18:40:13Z
- `mode`: `RESCORE_ONLY` (from `market_history.db.runs`); `run_metadata.json` links the run through `v3.run_id`
- `evidence_coverage`: `CALCULATION_ONLY`
- `run_kind`: `calculation_run`; `qualifying_history_observation=0`; `is_new_observation=0`
- `evidence_completeness`: `PARTIAL:completed=10/173,capped=34,failed=12`
- `configuration_hash`: `3a60ade7c542e653`
- `run_metadata.json.generated_at`: 2026-12-16T18:41:27Z
- The command was `DEEPSEEK_API_KEY= .venv/bin/python backend/scraper.py --rescore-only`. The log started at `Phase D/E`; there were no Phase A/B/C lines, HTTP requests, retries or 403s. No HTTP scraper is created on this path.

## Input snapshot counts

- `scrape_state.db`: **30,029** `sale_listings`; **0** `sale_reference_listings`; **3** `sale_rejected_listings`.
- Latest/only collection generation: `20261216T170148Z-acquisition-1774c717` (`started_at=2026-12-16T17:01:48Z`, `scope=max_areas=all`, `purpose=acquisition`, `completed=0`).
- `rent_cache.db`: **12,944** `rent_observations` (and 12,944 `rent_listing_projects`); `observed_at` range 2026-12-16T10:17:54Z–10:42:52Z.
- Rent cache values (all 12,944 observations): `evidence_status=legacy_v2_unverified`; `whole_unit_status=unknown`; `rental_term_status=unknown`; `price_semantic_status=UNRESOLVED`; `rental_frequency=unknown`; `area_unit_status=NULL`.
- `run_metadata.json`: `sale_listings_in_db=30029`, `areas_defined=154`, `areas_with_sale_data=65`, `rent_listings_in_cache=12944`, `rent_projects_with_data=958`, `sale_data_age_days=0`, `rent_data_age_days=0`.
- Metadata warning: “Only 65/154 state-qualified areas have sale data; run a full scrape to fill the gaps.”
- `market_history.db`: 16 runs total, `SUM(qualifying_history_observation)=0`. Before the final rescore it was 15 runs / sum 0. The new run added 30,029 `listing_snapshots`, 1,690 `project_snapshots`, 1,690 `segment_snapshots` (totals 372,371 / 18,522 / 11,224).

## Qualification gates — 30,029 sale rows

From `output/data_integrity_audit.csv` (which also contains 3 rejected rows; the counts below exclude them) and `run_metadata.json`:

| State | Count |
|---|---:|
| `data_integrity_valid` = true | 4,317 |
| `opportunity_eligible` = true | 29,588 |
| `price_reference_eligible` = true | 4,267 |
| `rent_estimate_eligible` = true | **0** |
| `investment_data_eligible` = true | **0** |
| `project_rank_eligible` = true | **0** |
| `material_review_required` = true | 1,188 |

- `price_reference_eligible` is an eligibility gate, not the same thing as a supported reference verdict. `price_reference_status`: SUPPORTED 14,714; INSUFFICIENT 14,763; CONTRADICTORY 444; INDICATIVE 108.
- `evidence_level`: SEARCH_CARD_ONLY 29,985; LIVE_PAGE_ONLY 44; DETAIL_FIELDS_MATCHED 0.
- `verification_freshness_status`: NOT_CHECKED 29,678; INACTIVE 307; ACTIVE 30; PRICE_CHANGED 14.
- `rent_confidence`: none 29,794; blank 235. `compatible_rent_count` is 0 for all 30,029 rows.
- `rent_exclusion_reason` categories in `rental_match_audit.csv`: `not_whole_unit` 23,728; `no_rental_observations_for_project` 6,066; blank 235.
- `unscored_reason`: “no compatible medium/high rent estimate” 29,794; “marketing title used as project name” 222; “missing price or built-up area” 8; “sale price semantics are not a supported whole-unit price” 5.
- Eligibility-reason strings contain `rent_estimate_not_qualified` on 30,029 rows, `evidence_level_search_card_only` on 29,985 rows, and `verification_freshness_not_checked` on 29,678 rows.
- `evidence_states` in `run_metadata.json`: `data_integrity_valid=4317`, `opportunity_eligible=29588`, `price_reference_eligible=4267`, `rent_estimate_eligible=0`, `investment_data_eligible=0`, `project_rank_eligible=0`, `material_review_required=1188`.
- `risk_levels`: LOW 28,367; MEDIUM 773; HIGH 272; CRITICAL 617. `suspicious_rows=6103`.
- Details: `detail_counts={checked:351, active:44, inactive:307, fetch_failed:0}`.

## Code locations relevant to the empty ranking

- `source/evidence.py` (same as `backend/evidence.py`), around lines 600–745: `qualify_rows` gate construction. `RANKABLE_EVIDENCE_LEVELS` at line 49 is `{DETAIL_FIELDS_MATCHED, AGENT_CONFIRMED, DOCUMENT_CONFIRMED}`. `rent_ok = _rent_eligible(row, config) and compatible >= min_unit_rent_comps` (line 721); `investment_data_eligible` (line 722) requires `data_integrity_valid`, `opportunity_eligible`, `rent_ok`, `independent >= ...`, a rankable evidence level, `fresh == ACTIVE`, `reference_status == SUPPORTED`, not `material`, no hard flags, and no eligibility reasons; `project_rank_eligible` (line 734) additionally requires `investment_data_eligible`.
- `source/project_ranking.py` (same as `backend/project_ranking.py`), `build_segment_metrics` at line 675: “Build every segment (including unqualified segments and zero-unit projects).” For a project with no qualified units it sets `no_project_rank_eligible_sale_units` at line 722, `Ranking Category=INSUFFICIENT_EVIDENCE` and `Ranking Status=UNRANKED`. Threshold constants read from config around lines 680–690.
- `config.yaml` (copy of `backend/config.yaml`): `project_ranking.thresholds.min_credible_sale_units: 5` (line 179), `min_rental_comparables: 5`, `min_unit_rent_confidence: medium` (line 181), `max_unit_gross_yield_pct: 15`. `rent_matching.require_whole_unit: true` and `require_long_term_monthly_rent: true` at lines 353–354; `min_medium_confidence_comps: 3` at line 349.
- `source/v3_pipeline.py` `process_v3` (line 700) orchestrates scoring, qualification and saving the run. `evidence_coverage` is set from mode at lines 440–450; a rescore returns `CALCULATION_ONLY`. Saving happens at line 983.
- `source/scraper.py`: `run_scraper` at line 3103; `--rescore-only` is parsed at line 3656 and leaves `scraper=None` (see line 3214 onwards); `--rescore-only` cannot be combined with `--refresh-rent` or `--scrape-reference` (lines 3144–3147).

## Context from the release report and recovery

- `FULL_REFRESH_PARTIAL`: full KL/Selangor refresh was attempted; portal began returning persistent HTTP 403 after 56 of 154 areas. 56 areas attempted: 34 capped, 12 failed, 9 complete, 1 confirmed zero. Reference collection and the production rent refresh did not run. These are real missing evidence, not a code operation.
- Prior pilot (isolated data) had 298 sale rows, 101 rent-eligible/scored and 1 shortlisted candidate. That used a different, smaller dataset with fresh rent/detail evidence; it is not the 30,029-row partial production data.
- Recovery note: the copied `market_history.db` failed `PRAGMA quick_check` (btree errors in `listing_snapshots` and `project_snapshots`) and a `GROUP BY run_id` aborted with `database disk image is malformed`. A read-only `sqlite3 .recover` made a copy that passes `integrity_check`. All 15 prior runs and 9,534 segment snapshots were preserved. Recovery kept 342,342 listing snapshots (corrupt file reported 342,380) and 16,832 project snapshots (reported 16,838): 38 listing and 6 project snapshot rows from earlier non-qualifying calculation runs were not restored; one lost-and-found project row remains in `lost_and_found`. See `release_report.md` §11 for full details and the original backup filename.
- Two uncommitted performance-only changes were made to complete the rescore: (1) `reference_engine.py` memoizes the pure `_reference_text_excluded` text classifier with `lru_cache(maxsize=65536)`; (2) `excel_export.py` uses `enumerate(rows, 2)` instead of `sheet.max_row` inside per-row loops. Tests were re-run: 268 tests OK, compileall passed.

## Specific outliers inspected

- Sunway Geo Residence: 19 rows (14 risk LOW, 5 CRITICAL; 14 opportunity-eligible; 0 rent/investment eligible). Listing `501310464` (RM123,000; 1,200 sqft; 3BR; 69.85% positive price anomaly) has `reference_basis=SMALL_SAMPLE_INDICATIVE`, `price_reference_status=INSUFFICIENT`, material review flagged (`small_sample_price_discrepancy`), evidence level SEARCH_CARD_ONLY, no rent. Earlier pilot candidate `502492948` (RM423,200; 829 sqft; 2BR) is also unqualified now: `price_reference_status=INSUFFICIENT`, material review flagged, no rent.
- TRX Residences: 23 rows (18 LOW, 5 CRITICAL; 18 opportunity-eligible; 0 rent/investment eligible); no qualified row.
- Largest positive price anomaly across the 30,029 rows: Montena listing `501119042` (RM171,000; 657 sqft; 71.05%), reference status INSUFFICIENT, 0 supporting external comparables, no rent. 272 rows have positive price anomaly ≥50%; all have `investment_data_eligible=false`. No gross/net yield is populated on any row (0 rent-eligible rows).

## What is not in this pack

The full multi-hundred-megabyte output CSVs and the three production SQLite databases are not attached. They remain in the repository (`output/` and the repository root). The selected CSV samples and all derived counts above are included. If you need a specific aggregate or row extract, ask for it explicitly.
