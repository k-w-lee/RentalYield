# RentalYield — Production Market Refresh Report (v3.1.4)

> **Superseded for final numbers — v3.1.5 review:** this report records the v3.1.4 run `20261217T034819Z-b5f21dce`. The final v3.1.5 completion-accounting review and current run `20261217T044348Z-4911277c` are in [docs/V3_1_5_COMPLETION_ACCOUNTING.md](V3_1_5_COMPLETION_ACCOUNTING.md). Where numbers differ, that report and `output/run_metadata.json` are authoritative.


Date: 2026-12-17 (Asia/Kuala_Lumpur)
Base reviewed commit: `dddd1f2ac80aa6d2b6f36fe35eced496836cf9ed`
Release status: **`FULL_REFRESH_PARTIAL`**
Portal outcome for this attempt: **`ACCESS_RESTRICTED`** (3 consecutive HTTP 403 responses; collection stopped)

## 1. Bottom line

The minimal v3.1.4 fixes are implemented and tested. They separate **collection
completion** from **evidence adequacy** and **investment attractiveness**, require
the actual intended acquisition + rental + dedicated-reference coverage for a
full-market observation/release, and remove the profitable-project prerequisite
from the release-status gate. Existing investment thresholds and financial
assumptions were not changed; five-year property appreciation remains **0.0%**.

The production-wide collection attempt was stopped immediately by the shared
portal circuit breaker: a bounded district-discovery request made 3 requests,
received 3 consecutive HTTP 403 responses and tripped the 3-response threshold.
No acquisition, reference, rental or listing-detail request followed that
restriction. The acquisition checkpoint (`20261216T170148Z-acquisition-1774c717`,
scope `max_areas=all`) and all existing data are preserved. The intended full
collection therefore remains incomplete and the release stays
**`FULL_REFRESH_PARTIAL`**.

An offline `--rescore-only --disable-ai` qualification pass was then run over the
preserved data. It recalculated every financial field and refreshed all CSV,
Excel and diagnostic outputs. Result: **752 financially scored properties, 64
investment-data-eligible properties, 0 default-shortlist-qualified properties,
0 qualified/ranked projects and 6 data-qualified-but-unattractive segments**.
All 64 investment-data-eligible properties fail the existing positive-net-worth
shortlist gate; there is no evidence of a code defect in that exclusion.

## 2. Minimal code fixes landed

Only `backend/v3_pipeline.py`, `backend/scraper.py`, the existing end-to-end
fixture it invalidated, and one new regression test file were changed.

1. **Historical qualification no longer treats “all started areas complete” as a
   full-market observation.** The `all_started_areas_complete` shortcut was
   removed from `qualifying_history_observation`
   (`backend/v3_pipeline.py:1514`). A FULL_REFRESH history observation now
   requires `collection_completion.complete` plus fresh sale and rent evidence.
   A fixture that had started one area out of two complete areas is now a
   calculation result, not a full-market observation; the existing positive e2e
   fixture now explicitly covers its patched one-area scope through all phases.
2. **Collection completion now needs acquisition, rental and dedicated-reference
   coverage.** `collection_completion_detail()` (`backend/v3_pipeline.py:889`)
   combines:
   - `_area_phase_coverage()` (`:761`) for latest-generation terminal acquisition
     coverage over all 154 configured KL/Selangor areas;
   - `_rental_coverage_detail()` (`:837`) for every identity-reconciled intended
     sale project having a fresh supported rental search (reusing fresh supported
     evidence; legacy-unverified/stale evidence is not coverage);
   - `_area_phase_coverage()` for the latest `market_reference` generation over
     all 154 areas (`sale_reference` coverage rows).
   Coverage is scoped to the latest generation for that purpose, so older or
   narrower-generation rows cannot manufacture completion. `CAPPED`, `FAILED`,
   `IN_PROGRESS`, blank and missing rows are blocking; `COMPLETE` and
   `CONFIRMED_ZERO_RESULT` are successful terminal outcomes.
3. **Release status no longer requires a profitable or ranked project.**
   `collection_release_status()` (`backend/scraper.py:3550`) returns
   `FULL_REFRESH_COMPLETED` only from `collection_completion.complete` (and no
   access restriction), never from `project_ranked > 0` or evidence adequacy.
   Evidence adequacy and investment attractiveness are separate metadata blocks.
4. **Evidence adequacy and investment attractiveness are reported separately.**
   `run_metadata.json` now contains independent `collection_completion`,
   `evidence_adequacy` and `investment_attractiveness` blocks. The latter
   reports qualified shortlist/project counts, ranked projects, unattractive
   projects and investment-data-eligible rows. A complete collection may have
   zero profitable properties.
5. **Resume safety repairs.** A failed page count is no longer skipped when an
   area resumes (`pages_fetched` is authoritative for the last successful page);
   the reference collection generation now verifies the intended scope before
   resuming an older checkpoint and uses the same full-market scope convention
   as acquisition.
6. **Operational instrumentation.** `run_metadata.json` records actual request
   use by phase (`district_discovery`, `sale_acquisition`, `market_reference`,
   `rent_refresh`, `detail_verification`) and `--disable-ai` explicitly turns
   off paid AI calls and sets its call limits to zero.

**Unchanged:** all existing investment qualification thresholds and financial
assumptions in `backend/config.yaml`; `net_worth_5y.property_appreciation_percent`
is still `0.0`; no threshold relaxation was made and no quality gate was
bypassed. No architecture rewrite was begun.

## 3. Tests

```text
.venv/bin/python -m compileall -q backend
.venv/bin/python -m unittest discover -s backend/tests
```

Result: **306 tests, OK** — the 298-test baseline was preserved (the positive
e2e fixture was updated only to give its patched one-area scope complete phase
coverage) and **8 new regressions** were added in
`backend/tests/test_v314_collection_completion.py`:

- only-started-area acquisition is not full-market coverage;
- an older complete generation cannot count towards the latest generation;
- completion requires acquisition + rental + reference coverage;
- completing only a started area cannot establish a history observation;
- a complete collection can record a history observation with zero profitable
  rows (evidence adequacy/attractiveness reported separately);
- a completed collection releases with zero ranked projects;
- incomplete/restricted/targeted/rescore/partial runs stay `FULL_REFRESH_PARTIAL`;
- a failed page is retried instead of skipped on resume.

The complete suite result is recorded in `production_test_results.txt`.

## 4. Backups and preservation

Before the collection attempt, SQLite-consistent backups of all three production
databases were made with the SQLite online backup API (not file copies) at
`2026-12-17T03:44:09Z`. Source and backup both passed `PRAGMA integrity_check`
(`ok`). Full hashes and table counts are in `output/v314_db_backups.json`.

| Database | Backup | Bytes | Integrity |
|---|---:|---:|---|
| scrape_state.db | `scrape_state.v314-backup-20261217T034409Z.db` | 32,428,032 | ok |
| rent_cache.db | `rent_cache.v314-backup-20261217T034409Z.db` | 16,003,072 | ok |
| market_history.db | `market_history.v314-backup-20261217T034409Z.db` | 1,607,671,808 | ok |

The source SHA-256 and backup SHA-256 are both recorded. SQLite backup preserves
logical content; its file page layout need not be byte-identical to the live
source. All earlier historical and migration backups were retained untouched.

Preserved observations after the offline rescore:

- **30,029** sale observations (no acquisition data was lost or replaced);
- **13,398** rent observations: **567** current-provenance, **401** fresh
  supported rental observations, **12,831** legacy-unverified (excluded);
- **430** dedicated unrestricted reference observations (69 distinct projects);
- **97** fully matched fresh detail observations (97 units);
- all existing historical runs and the previous migration backups remain.

The final offline run did not alter these counts. All three production databases
again passed `PRAGMA integrity_check` (`ok`) after the rescore, and
`market_history.db` has 19 runs with 0 qualifying history observations
(including the new `RESCORE_ONLY` calculation run
`20261217T034819Z-b5f21dce`).

## 5. Production collection attempt — access restriction

At `2026-12-17T03:47:32Z` the intended acquisition batch began with live district
discovery. The discovery preflight had an explicit `RequestBudget(20)` and the
shared `PortalAccessBreaker` (threshold 3 consecutive 403s) enabled. It made
**3 HTTP requests**, all three returned **HTTP 403**, and the breaker tripped.
Collection stopped immediately; no further acquisition, reference, rental or
detail request was made. No database was modified by this attempt; the
checkpoint generation and its 56 observed area rows are intact.

`output/v314_portal_access.json` records the restriction; the release gate sees
`access_restricted=true` and cannot mark completion. The intended remaining
phases (rest of acquisition for the 154-area scope, `--scrape-reference`, rent
refresh, detail verification) were not started after the restriction. Paid AI
was explicitly disabled for the offline rescore (`--disable-ai`, empty provider
keys), and **0 paid AI calls** were made.

### Actual HTTP requests by phase — v3.1.4 production attempt

| Phase | Requests | Successes | 403 |
|---|---:|---:|---:|
| District discovery (preflight) | 3 | 0 | 3 |
| Sale acquisition | 0 | 0 | 0 |
| Dedicated market reference | 0 | 0 | 0 |
| Rent refresh | 0 | 0 | 0 |
| Detail verification | 0 | 0 | 0 |
| **Total** | **3** | **0** | **3** |

For context only, the preceding v3.1.3 targeted collection (the baseline before
this attempt and not part of the v3.1.4 counts above) used 151 requests: 32
rental, 29 reference and 90 detail. Those counts are recorded in
`docs/V3_1_3_COLLECTION_REPORT.md`; they did not perform acquisition or close the
full-market scope.

## 6. Final qualification state after the offline rescore

All figures below are from `output/run_metadata.json` (generated
`2026-12-17T04:01:11Z`, run `20261217T034819Z-b5f21dce`,
`evidence_coverage=CALCULATION_ONLY`, `qualifying_history_observation=false`).

| Measure | Value |
|---|---:|
| Configured state-qualified areas | **154** |
| Latest acquisition generation: complete (incl. confirmed zero) | **10** |
| Latest acquisition generation: capped | **34** |
| Latest acquisition generation: failed | **12** |
| Latest acquisition generation: not started/missing | **98** |
| Latest acquisition generation observed rows | **56** |
| Areas with any sale data (all generations) | 65 |
| Dedicated-reference area coverage complete | **0 / 154** (none started in its own generation; 430 dedicated observations exist from targeted work) |
| Rental coverage: projects with fresh supported evidence | **17 / 1,248** |
| Fresh sale observations (raw, 0–7d) | **4,591** |
| Fresh data-integrity-valid sale observations / units | **4,305 / 4,255** |
| Stale sale observations (181–365d) | **25,438** |
| Fresh supported rental observations | **401** |
| Current-provenance rental observations | **567** |
| Legacy-unverified rental observations still excluded | **12,831** |
| Dedicated unrestricted reference observations | **430** (69 projects) |
| Fully matched fresh detail observations / units | **97 / 97** |
| Financially scored properties (gross yield populated) | **752** |
| Investment-data-eligible properties | **64** |
| Default-shortlist-qualified properties | **0** |
| Data-qualified but unattractive project segments | **6** |
| Ranked qualified projects | **0** |
| Financial invariant failures (752 scored rows) | **0** |

The legacy `evidence_completeness` summary reports `completed=10/154` but also
counts 73 state-qualified `scrape_state` rows across all generations. The new
`collection_completion.acquisition` is the authoritative same-generation view:
56 observed (10 complete, 34 capped, 12 failed) and 98 not started. All three
collection phases are incomplete; the explicit blocking reasons are recorded in
`collection_completion.blocking_reasons`:

- acquisition coverage 10/154 complete (capped=34, failed=12, not_started=98);
- rental coverage 17/1,248 projects;
- dedicated reference coverage 0/154 areas.

### Remaining evidence gaps

From the post-rescore `project_research_queue.csv` (4,308 canonical segments):

- **4,266** segments lack the minimum compatible rental coverage;
- **4,307** lack mandatory matched detail coverage;
- **3,972** retain an unrestricted reference gap.

The new 20-row targeted plan would need **125** requests (0 rental, 40 dedicated
reference, 85 detail); it was not executed because portal access was restricted.
Sale freshness remains the dominant gap: 25,438 of 30,029 raw sale observations
are older than 30 days. The partial acquisition generation covers 56 of the 154
configured areas; 98 have not been started in that generation.

### Financial invariant validation

Across all **752** scored rows: **0** `financial_invariant_reasons` failures, **0**
gross-yield identity mismatches and **0** annual-rent identity mismatches
(`annual_rent == monthly_rent * 12`, `gross_yield_pct == annual_rent / price *
100`, `cumulative_wealth_creation_5y == average_monthly_wealth_creation_5y * 60`,
and the other existing invariant checks). The check used the unchanged
configured tax model and 0.0% five-year appreciation.

## 7. Data-qualified but unattractive project segments

The six `DATA_QUALIFIED_UNATTRACTIVE` segments (data-qualified but failing the
existing wealth-creation attractiveness tests) are:

| Project | Segment | Median 5Y monthly net worth (RM) | Median gross yield | Reasons |
|---|---|---:|---:|---|
| M City | 1BR · 750-1000 sqft | -673 | 6.52% | median_wealth_creation_not_positive; positive_wealth_creation_rate_below_threshold |
| Serviced Residence @ Razak City Residences (RC Residences) | 2BR · 750-1000 sqft | -660 | 6.28% | same |
| The Leafz @ Dedaun | 2BR · 1000-1300 sqft | -1,085 | 5.35% | same |
| Arte Plus | 2BR · 750-1000 sqft | -1,144 | 4.57% | same |
| Suite Enesta | 3BR · 1300-1600 sqft | -1,418 | 5.24% | same |
| Pantai Hillpark 5 | 3BR · 1000-1300 sqft | -1,107 | 5.17% | same |

They are reported separately from the qualified shortlist; they are not
investment recommendations.

## 8. Zero-shortlist exclusion report — economics, not a defect

`output/shortlist_exclusion_report.csv` contains **all 64**
investment-data-eligible properties that fail default-shortlist qualification
(it is copied into the diagnostic bundle). Every one has
`default_shortlist_eligible=no` and the exact exclusion reason
**`net_worth_not_positive`**; no other shortlist gate is failing those rows.

| Field | Value across the 64 excluded eligible properties |
|---|---|
| Gross yield range | 3.23% – 6.96% |
| After-tax cash flow range (RM/month) | -2,117.57 – -115.28 |
| 5-year average monthly net-worth improvement range (RM/month) | -2,578.86 – -261.78 |
| Median 5-year average monthly net-worth improvement | -1,006.26 |
| Credibility | all `credibility_eligible=yes`; LOW 62 / MEDIUM 2 |
| Verification | all ACTIVE / DETAIL_FIELDS_MATCHED |

The report has one row per eligible property with: Listing ID; Project; Segment;
asking price; supported monthly rent; rent confidence; gross yield; after-tax
cash flow; five-year average monthly net-worth improvement; credibility score
and eligibility; risk level; verification/freshness and evidence level; detail
match flag; default-shortlist flag; and the exact shortlist exclusion reasons.
The closest candidate (Neu Suites, listing 502272056) still has -RM261.78/month
five-year average net-worth improvement. The zero shortlist is therefore the
existing positive-net-worth economic gate operating as configured, not a
profitable-project prerequisite in the release-status logic.

## 9. Outputs refreshed

The post-rescore pass refreshed all local production outputs, including
`all_sales_listings.csv`, `unscored_sales_listings.csv`, `top_shortlist.csv`,
`best_project_ranking.csv`, `best_projects_qualified.csv`,
`project_segment_ranking.csv`, `project_eligibility_audit.csv`,
`project_research_queue.csv`, `targeted_collection_plan.csv`,
`opportunity_watchlist.csv`, `market_reference_comparables.csv`,
`data_integrity_audit.csv`, `rental_match_audit.csv`, `suspicious_listings.csv`,
`project_history.csv`, `verification_audit.csv`, `rental_yield_v3.xlsx` and
`run_metadata.json`.

New v3.1.4 artifacts:

- `docs/PRODUCTION_REFRESH_REPORT.md` — this report;
- `output/production_refresh_summary.json` — machine-readable report numbers;
- `output/shortlist_exclusion_report.csv` — the 64-row exclusion report;
- `output/v314_portal_access.json` — access-restriction record;
- `output/v314_db_backups.json` — verified backup manifest;
- `output/diagnostic_bundle_v314/` and
  `output/rentalyield_v314_diagnostic_bundle.zip` — compact text-only bundle
  with current run metadata, qualification counts, representative scored
  properties, project summaries and the exclusion report.

`output/run_metadata.json` now carries the post-fix `FULL_REFRESH_PARTIAL`
result (generated `2026-12-17T04:01:11Z`) and the separate collection,
evidence-adequacy and investment-attractiveness blocks; no v3.1.2 metadata is
presented as a current result.

## 10. What remains before `FULL_REFRESH_COMPLETED`

With portal access once again permitted, the remaining intended work is the
bounded full-market acquisition completion for the 154 configured areas,
reference collection (`--scrape-reference`), the remaining fresh compatible
rental refresh (1,231 projects currently uncovered) and mandatory detail
verification for the newer promising segments. Until all three collection
phases have terminal coverage for the intended scope, the status remains
**`FULL_REFRESH_PARTIAL`**. No quality gate was relaxed to manufacture
investment opportunities.
