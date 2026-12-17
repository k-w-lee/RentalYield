# RentalYield v3.1.2 — Offline Evidence Recovery, Research Queue and Targeted Qualification

**Date:** 2026-12-17 (Asia/Kuala_Lumpur)
**Baseline:** v3.1.1 working tree at `95e53b5` (continuation of `9224804` plus the two performance-only fixes)
**Release status:** `FULL_REFRESH_PARTIAL` (unchanged)
**Mode of this release gate:** offline `--rescore-only` on verified database copies; **zero portal requests, zero paid-AI calls**
**Final configuration hash:** `8490d5ea219b6455`
**Final run:** `20261217T020037Z-7483a46a` (v3.1.1 baseline was `20261216T183238Z-021cc364`)

**Recoverability bottom line:** **0 of 12,944 production rental observations are recoverable.** The only genuinely recoverable retained content is **18 cached detail payloads (18 sale observations)** restored from the original cached payloads. 252 isolated pilot rent observations pass the verification audit for a future explicit import review, but none were imported.

> The snapshot still has no usable production rent evidence and no dedicated unrestricted
> sale-reference observations. Therefore the qualified investment outputs remain empty.
> **Zero qualified projects and zero qualified properties is the correct result under the
> current gates.** The new project research queue is a diagnostic evidence-collection
> priority list and is not an investment ranking.

## 1. Before/after counts

The before column is the v3.1.1 final offline snapshot (run `20261216T183238Z-021cc364`).
The after column is the v3.1.2 offline rescore. No records were deleted and no quality
gate was relaxed.

| Measure | Before (v3.1.1) | After (v3.1.2) |
|---|---:|---:|
| sale_listings | 30,029 | 30,029 |
| sale_reference_listings | 0 | 0 |
| rent_observations | 12,944 | 12,944 |
| scored listings (with qualified financials) | 0 | 0 |
| unscored listings | 30,029 | 30,029 |
| top_shortlist qualified rows | 0 | 0 |
| best_projects_qualified rows | — (new file) | 0 |
| best_project_ranking diagnostic rows | 1,690 | `1,434` |
| project_segment_ranking rows | 1,690 | `1,434` |
| project_eligibility_audit rows | — (new file) | `1,434` |
| project_research_queue rows | — (new file) | `4,308` |
| targeted_collection_plan rows | — (new file) | `20` |
| opportunity_watchlist rows | 29,588 | `29,588` |
| suspicious_listings rows | 6,103 | `5,796` |
| evidence_recovery_report rows | — (new file) | 42,973 |
| distinct canonical project IDs in current sale snapshot | 1,690 project rows | 1,434 project rows |
| `data_integrity_valid` | 4,317 | 4,317 |
| `opportunity_eligible` | 29,588 | 29,588 |
| `price_reference_eligible` | 4,267 | 4,267 |
| `rent_estimate_eligible` | 0 | 0 |
| `investment_data_eligible` | 0 | 0 |
| `project_rank_eligible` | 0 | 0 |
| `material_review_required` | 1,188 | 1,433 |
| evidence level DETAIL_FIELDS_MATCHED | 0 | 18 |
| evidence level LIVE_PAGE_ONLY | 44 | 26 |
| evidence level SEARCH_CARD_ONLY | 29,985 | 29,985 |
| `price_reference_status=SUPPORTED` | 14,714 | `14,783` |
| `price_reference_status=INSUFFICIENT` | 14,763 | `14,475` |
| `price_reference_status=CONTRADICTORY` | 444 | `444` |
| `price_reference_status=INDICATIVE` | 108 | `327` |
| production history qualifying months | 0 | 0 |

After identity consolidation, the 1,690 legacy+source-ID fragments resolve to 1,434
geographic-name projects. The lost 256 rows are duplicate canonical project IDs for the
same development, not lost listings: all 30,029 sale observations remain. Correct
geographic state from `listing_region` also resolved 9 further legacy name/region
fragments (for example, KL-scoped keyword results whose portal region is Selangor).

The totals below are the machine-readable evidence in `output/run_metadata.json`
(`freshness`, `coverage_scope`, `suspicious_classes`, `suspicious_categories_multilabel`,
`evidence_recovery`, `research_queue`, `qualified_outputs`) and the CSVs.

## 2. Phase A — offline evidence recovery

### 2.1 Source inventory

`output/evidence_source_inventory.csv` inventories every local database, backup, raw
sample and isolated pilot source considered. Key facts from actual rows:

- Production `scrape_state.db`: 30,029 sale rows, 0 `sale_reference_listings`, 3
  `sale_rejected_listings`; only the 4,591 v3.1.1 acquisition rows retain
  `listing_meta_json`, raw price fields, parser version and payload hash.
- Production `rent_cache.db`: 12,944 rent observations, all with
  `evidence_status=legacy_v2_unverified`, `source_evidence=legacy_v3_migration`,
  `whole_unit_status=unknown`, `rental_term_status=unknown`,
  `rental_frequency=unknown`, `price_semantic_status=UNRESOLVED` and
  `area_unit_status IS NULL`. `parser_version`, `raw_price_*`,
  `source_payload_hash` and `source_observed_at` are NULL for all 12,944.
- The v1/v2 rent-cache migration backups contain only normalized numbers (listing ID,
  project, rent, bedrooms, bathrooms, area, address, URL, scraped timestamp) and no
  raw price text, whole-unit status, term, frequency or area-unit provenance.
  `rent_cache.v3-backup-...db` is a zero-byte file.
- The sale backups (v1/v3.1.1) contain 26,900 legacy rows with no retained
  `listing_meta_json`/raw card payload for those rows; there is no other sale raw source.
- Production history has 379 cached detail payloads (351 match current sale rows);
  verification cache has 57 cached AI responses (not new evidence and not used to
  qualify anything). History backups retain the same 379 detail payloads.
- The isolated pilot has 434 provenance-bearing rent observations, 298 acquisition sale
  rows, 294 dedicated reference rows, 72 active detail payloads and 6 separate history
  runs. It was not read by the production rescore.
- Only 26 retained raw-sample JSON files exist under `pilot/output/raw_samples`; all are
  pilot acquisition/reference search-page samples. No production rent raw payload or
  production detail HTML was found.

### 2.2 Recovery result

`output/evidence_recovery_report.csv` contains one row per evaluated production
observation (12,944 rent + 30,029 sale = 42,973 rows):

- **Rent: 0 of 12,944 observations are recoverable.** Every one has
  `recovery_decision=UNRESOLVED_LEGACY_PROVENANCE_MISSING`. No original rent payload
  exists; whole-unit status, tenancy term, payment frequency and area units were not
  inferred from price magnitude.
- **Legacy sale provenance: 0 of 25,438 legacy sale observations have recoverable raw
  card evidence.** The sale backups carry no raw card payload for these rows.
- **Cached detail payload recovery: 18 of 379 cached detail payloads (18 sale
  observations) were recovered** by reparsing the original cached payload with the
  current validated price/area/bedroom parsers. The original `fetched_at` timestamp,
  content hash and listing identity were preserved. 44 active detail pages existed
  before; 18 now pass the mandatory field-level gate (DETAIL_FIELDS_MATCHED + ACTIVE),
  26 remain LIVE_PAGE_ONLY, 307 are inactive/removed. 351 cached detail payloads match
  current sale rows (the other 28 are not in the current sale snapshot).
- No recovered detail-only row qualifies: the compatible rent and other gates still
  block it. Recovery does not mean investment eligibility.

`output/cached_detail_recovery_audit.csv` records the decision for all 379 payloads.
`output/evidence_recovery_summary.json` records counts including
`rent_observations_recoverable=0`, `cached_detail_payloads_recovered=18`,
`recovered_rows_total=18`.

### 2.3 Pilot isolation

`output/pilot_import_audit.csv` verifies all 434 pilot rent observations without
importing any: identity (canonical production match), freshness, provenance,
duplicate status (including legacy-ID upgrade candidates) and compatible production
segment coverage are checked separately. 252 are eligible for an explicit operator
import review; 0 were imported. No pilot history run was copied to production.
Pilot history (6 runs) remains separate, and production has no new qualifying history.

## 3. Phase B — canonical identity mismatch diagnosis and fix

The five required examples are in `output/project_identity_audit.csv` (all 42 rows for
Sunway Geo Residence and TRX Residences plus marketing-copy/unresolved groups are kept
in the same audit). `output/project_identity_alias_audit.csv` records all 364 source-ID
groups and their decisions.

| Listing | Project | Recorded state | Portal listing_region | Source project ID | Canonical before | Canonical after | Parser |
|---|---|---|---|---|---|---|---:|
| 501310464 | Sunway Geo Residence | Selangor | — (legacy) | — | selangor::sunway-geo-residence | selangor::sunway-geo-residence | legacy absent |
| 502492948 | Sunway Geo Residence | Kuala_Lumpur | Selangor | 6134 | source::6134 | selangor::sunway-geo-residence | 3.1.1 |
| 502379806 | Sunway Geo Residence | Kuala_Lumpur | Selangor | 6134 | source::6134 | selangor::sunway-geo-residence | 3.1.1 |
| 501060566 | TRX Residences | Kuala_Lumpur | — (legacy) | — | kuala-lumpur::trx-residences | kuala-lumpur::trx-residences | legacy absent |
| 501048012 | TRX Residences | Kuala_Lumpur | Kuala Lumpur | 18014 | source::18014 | kuala-lumpur::trx-residences | 3.1.1 |

All five had 20 legacy rent observations associated with the state/name canonical ID
(`selangor::sunway-geo-residence` / `kuala-lumpur::trx-residences`), but the source-ID
rows could not see them. The cause is **canonical identity fragmentation**, not a
legitimate segment difference:

1. v3.1.1 assigns `source::<portal development id>` to newly scraped rows but legacy
   rows and the entire rent cache use `<state>::<name>`.
2. Where an area keyword was configured under the wrong state ("Sunway Spk" under
   Kuala_Lumpur), `state` is the search-scope state while the portal's own
   `listing_region` says Selangor. The address also says Selangor. The old identity
   used the search scope, splitting Sunway Geo Residence from its legacy Selangor rows.

**Fix.** `identity.conservative_source_aliases()` maps a source-ID group to the
state/name canonical ID only when the group has one source canonical ID, one exact
project name, one geographic identity (portal `listing_region` first, otherwise
state) and a one-to-one target across all source groups. It never merges by display
name alone. Result: 363 source groups (4,558 rows) applied; one group (`source::15504`,
24 rows, two project names) stayed ambiguous and is retained for review; 9 rows
without a source project ID keep their name/geography identity. There were no target
collisions. The current snapshot's distinct project count falls from 1,690 to 1,434
because the duplicated identities are unified; no listings were removed. A regression
test confirms legacy and new rows for the same real development share the canonical
ID, while same display name in a different state remains distinct.

`v3_pipeline.process_v3` re-applies the audited aliases after the history unit map is
loaded, so the canonical fix survives `history.resolve_units` (which preserves old
persisted IDs).

## 4. Phase C — rental diagnostics, evidence freshness and TTL

The ambiguous `not_whole_unit` label is gone. Rental matching now records all
applicable reasons and separates blocking compatibility failures from non-blocking
evidence gaps via `rent_exclusion_codes` and `rent_evidence_gap_codes`.

New diagnostic vocabulary (used in `rental_match_audit.csv` and data-integrity audit):
`LEGACY_RENT_PROVENANCE_MISSING`, `WHOLE_UNIT_STATUS_UNKNOWN`,
`CONFIRMED_ROOM_OR_PARTIAL_RENT`, `RENTAL_TERM_UNKNOWN`, `RENT_FREQUENCY_UNKNOWN`,
`AREA_UNIT_UNKNOWN`, `NO_PROJECT_RENT_OBSERVATIONS`, `NO_COMPATIBLE_SEGMENT_RENTS`,
`RENT_EVIDENCE_EXPIRED`.

- Unknown whole-unit status is classified `WHOLE_UNIT_STATUS_UNKNOWN` (plus
  `LEGACY_RENT_PROVENANCE_MISSING` for legacy rows), never as a confirmed room rental.
  A confirmed room/partial ad is the only source of `CONFIRMED_ROOM_OR_PARTIAL_RENT`.
- All applicable exclusion reasons are retained rather than stopping at the first
  failure. Existing compatibility gates (whole unit, monthly frequency, non-short-term,
  bedrooms, property type, layout, area band, freshness) are unchanged.
- `standard_monthly_unconfirmed` means an advertised standard monthly rent with no
  signed tenancy; it is accepted advertisement-level semantics like before. No agreed
  lease duration is invented. The `long_term` label is not asserted.
- `is_project_rent_fresh()` now requires usable evidence in addition to a recent
  search timestamp: current (not legacy) observations, whole-unit, monthly,
  non-short-term, validated area unit, not identity-ambiguous and within
  `max_rent_age_days`. A wholly unverified legacy cache with a timestamp seconds old
  no longer suppresses a refresh.
- The cache TTL was reduced from 31 to 30 days and is clamped in code to
  `data_quality.max_rent_age_days`; the old TTL could outlive the 30-day evidence-age
  gate by one day. `scrape_rent_for_projects()` also calls the segment-coverage
  shortage check before skipping a project as fresh.
- Final rental distribution: 12,944 raw observations, all 0–7 days old; **0 fresh
  supported rental observations**, **12,944 legacy-unverified**. Freshness is not the
  blocker; provenance is.
- After alias reconciliation the migration sees rent associations for more rows:
  `NO_PROJECT_RENT_OBSERVATIONS` is 2,898 rows (previously `no_rental_observations_for_project`
  6,066), and 26,896 rows carry `LEGACY_RENT_PROVENANCE_MISSING` together with
  `WHOLE_UNIT_STATUS_UNKNOWN` and `RENT_FREQUENCY_UNKNOWN` (all counted per applicable
  reason, not first-failure only). The 3,168 fewer no-project rows now get an honest
  provenance diagnosis instead of a false "no rent" statement. `RENTAL_TERM_UNKNOWN`
  and `AREA_UNIT_UNKNOWN` are recorded as non-blocking evidence gaps (they do not
  silently relax or add a compatibility gate); they remain visible in
  `rent_evidence_gap_codes`.

## 5. Phase D — qualification ordering and recovery re-entry

`scraper.calculate_all_metrics()` now applies the conservative identity mapping and
records `geographic_state` from the portal listing_region. `v3_pipeline.process_v3()`
recomputes rent matching/financial inputs from the current repositories when the
supplied lists map to the same persisted snapshot, then restores detail evidence,
resolves identity, validates semantics, builds references, rebuilds financial analysis
for every row with rent-derived financial inputs, and only then applies qualification.
The final partition is rebuilt from the evidence-derived `monthly_rent` inputs, not
from an old `_is_scored` flag. Shortlist eligibility still requires
`investment_data_eligible` and every existing gate; no provisional score bypass exists.

- **Integration proof:** an initially all-unscored snapshot (empty rent cache) produces
  usable diagnostics and empty qualified outputs. After the genuine retained rent
  evidence is restored, the old unscored lists passed again to `process_v3` recalc and
  qualify through the production path (tests 07/08/17/18).
- **Recovery gap:** deleting historical snapshot rows while keeping current evidence
  did not change qualification; only a current evidence dependency can block it.
- Net result: still **0 qualified financial rows**, **0 scored**, **0 shortlist**, 0
  ranked projects/segments. This is correct: all 12,944 rental observations remain
  legacy-unverified.

## 6. Phase E — reference evidence source coverage

Before: 14,714 `price_reference_status=SUPPORTED`, with zero dedicated unrestricted
sale-reference observations. After: `14,783` SUPPORTED (+69), `14,475` INSUFFICIENT
(−288), `444` CONTRADICTORY (unchanged), `327` INDICATIVE (+219). The movement is due
to consolidating 363 source-ID projects into their true canonical projects plus the
18 recovered detail payloads; no rent evidence changed. Correct grouping exposes more
same-project and comparable evidence and more cluster-review flags
(`material_review_required` 1,188→1,433, almost entirely
`cluster_contamination_review` 279→516) rather than relaxing any gate.

`output/reference_source_population_audit.csv` (per subject, with `comp_listing_ids`,
source population, budget-filter status, source search purposes, per-population
counts, comparable age range and observation times) and
`output/reference_source_population_summary.json` show:
subject source-population labels are `ACQUISITION_BUDGET_FILTERED_ONLY` 18,450 and
`NONE` 11,579 (no row has a dedicated unrestricted/transaction/historical ref);
`SUPPORTED` has 0 rows with unrestricted reference coverage.

- All `14,783` SUPPORTED verdicts are based on
  `ACQUISITION_BUDGET_FILTERED_ONLY` asking-price comparables. 14,783 of 14,783 supported rows depend only on this population and 0 include a dedicated unrestricted or transaction comparable;
- 0 dedicated unrestricted asking-price reference observations exist
  (`sale_reference_listings=0`); 0 transaction evidence (no recorded sales; the sale
  `transaction_type=SUBSALE` is advertised listing semantics, not a transaction);
  0 historical asking-price comparisons entered a supported verdict.
- The `4,354` distinct comparable listing IDs are all acquisition observations
  (parser 3.1.1, advertised SUBSALE asking prices, asking prices priced RM100,000–RM1,000,000
  budget filter). They are not transactions or verified valuations. The source label
  now says so explicitly; no asking price is labelled a transaction.
- Acquisition-budget truncation is real: below-RM100k and above-RM1m observations never
  enter the pool; no unrestricted population exists to measure the missing coverage.
  Internally consistent low-price clusters remain subject to the existing
  material-anomaly/cluster corroboration rules (detail support + independent
  near-price supporting observations from at least two projects). One supported row (listing 43151058, Banyan Tree Signatures) is corroborated through
  the existing material-anomaly rule only after its recovered detail evidence; 204
  SUPPORTED rows still carry a material_review_required flag (mostly invalid sale
  price semantics / bait language inherited from the card), and SUPPORTED remains a
  reference-corroboration label, never an investment qualification. We did not relabel
  SUPPORTED acquisition-only corroboration as a transaction or valuation.

## 7. Phase F — separated outputs and the project research queue

New/updated exports:

| File | Meaning |
|---|---|
| `top_shortlist.csv` | qualified individual opportunities only; 0 rows |
| `best_projects_qualified.csv` | genuinely qualified project rankings only; 0 rows |
| `project_eligibility_audit.csv` | all `1,434` current project/segment eligibility records, diagnosed and unranked |
| `project_research_queue.csv` | segmented evidence-collection priority list, NOT an investment ranking (`4,308` rows) |
| `targeted_collection_plan.csv` | bounded top-`20` collection plan for the queue |
| `opportunity_watchlist.csv` | retained unqualified individual opportunities (`29,588` rows) |
| `evidence_recovery_report.csv` | one row per evaluated production observation |
| `reference_source_population_audit.csv` | reference source population evidence per subject |
| `project_identity_audit.csv` | focus + marketing/unresolved identity audit |
| `project_identity_alias_audit.csv` | all source-ID alias decisions |
| `cached_detail_recovery_audit.csv` | all 379 cached detail payload decisions |
| `evidence_source_inventory.csv` | all local evidence sources checked |
| `pilot_import_audit.csv` | pilot verification only; no import |
| `evidence_recovery_summary.json`, `reference_source_population_summary.json` | exact machine counts |

Backward-compatible diagnostic exports remain: `best_project_ranking.csv`,
`project_segment_ranking.csv`, `data_integrity_audit.csv`, `rental_match_audit.csv`,
`verification_audit.csv`, `market_reference_comparables.csv`, `suspicious_listings.csv`,
`project_history.csv`, `all_sales_listings.csv`, `unscored_sales_listings.csv`.
They remain diagnostic; the workbook's qualified sheets are sourced only from the
qualified files/rows.

### 7.1 Research queue method (documented and deterministic)

Rows are canonical project + bedroom/layout/property type/size band segments from
observed sale advertisements. Marketing-copy project names, unresolved identities and
any already-qualified rows are excluded. The five components are 0–100 scores weighted
exactly as configured:

- **Evidence readiness (35%)** — mean of five unit-level shares: supported project
  identity, supported sale price semantics, validated area unit, confirmed sale
  transaction type, retained parser/provenance.
- **Independent usable sale-unit coverage (25%)** — distinct data-integrity-valid sale
  units capped at the configured five-unit segment minimum.
- **Existing compatible evidence availability (20%)** — 60% compatible independent
  rental units (capped at 5), 20% supported-reference units (capped at 5), 20% matched
  detail units (capped at 5).
- **Freshness and identity quality (15%)** — mean of the fresh-unit share (age within
  30 days) and identity-supported-unit share.
- **Acquisition-budget suitability (5%)** — share of units whose observed asking price
  is within the configured RM100k–RM1m acquisition bound; no discount reward.

Deterministic order: priority desc, evidence-readiness desc, data-integrity-valid sale
units desc, compatible rental evidence desc, matched detail evidence desc, canonical
project ID asc, segment key asc. The queue values are observed advertised asking
prices, not valuations; the queue contains no yield, net-worth, discount or provisional
investment score. Every row is labelled
`RESEARCH_PRIORITY_DIAGNOSTIC_NOT_INVESTMENT_RANKING`, `Is Investment Ranking=no`, and
`Is Investment Recommendation=no`.

### 7.2 Hypothetical required-rent scenarios

Two optional break-even fields use the existing validated loan/cost/tax/maintenance/
vacancy model on the segment's median observed asking price and median observed area:
`Required Monthly Rent — Zero Recurring After-Tax Cash Flow` and
`Required Monthly Rent — Zero 5Y Avg. Monthly Wealth Creation`. Both are explicitly
labelled **hypothetical break-even solutions, not estimated achievable rent**, and are
never used as actual rent, yield, score or ranking. `Required-Rent Scenario Is Not
Achievable-Rent Estimate=yes` and the basis text is present on every queue row.

## 8. Phase G — metadata, coverage denominator, suspicious rows and access breaker

### 8.1 Freshness distribution instead of global timestamps

The previous `sale_data_age_days=0` / `rent_data_age_days=0` scalars (maximum timestamp
age only) are removed. `run_metadata.json.freshness` now reports:

- Raw sale observation age distribution: `0-7d: 4,591`, `181-365d: 25,438`; raw total
  30,029. **Fresh data-integrity-valid sales: 4,317 observations (4,267 distinct
  units).**
- Raw rental age distribution: `0-7d: 12,944`; raw total 12,944. **Fresh supported
  rental observations: 0; legacy-unverified rental observations: 12,944.**
- **Fully matched fresh detail evidence: 18 observations / 18 units.**
- Reference coverage by source population (the summary object above).
- **Qualified financial rows: 0**; rows with gross-yield financials: 0.

### 8.2 Coverage denominator reconciliation (actual rows)

- `cities.json` defines **154** state-qualified areas (Kuala_Lumpur 49 + Selangor 105).
- `scrape_state` has **173** `listing_type='sale'` rows: **73** state-qualified rows
  (49 KL + 24 Selangor) plus **100** legacy rows with `state=''`. The 100 legacy rows
  are not part of the configured state-qualified universe.
- Of the 154 configured areas, **81 have no scrape_state row at all**; the 73 that do
  have rows are exactly the state-qualified rows.
- Completed state-qualified areas: **10** = 9 `COMPLETE` + 1 `CONFIRMED_ZERO_RESULT`
  (10/154 = 6.49%; 10/73 = 13.70% of started areas). 34 CAPPED, 12 FAILED, 17 rows
  with blank/legacy coverage status.
- Therefore `completed=10/173` in v3.1.1 was **not** a 173-area configured denominator.
  The corrected string is
  `PARTIAL:configured=154,completed=10/154,state_qualified_rows=73,not_started=81,capped=34,failed=12,status_blank=17,legacy_unqualified_rows_excluded=100`.
  The 100 legacy state-blank rows and 81 not-yet-started configured areas are shown
  explicitly. `areas_with_sale_data=65` is a separate sale-row area count and is not a
  completeness denominator.

### 8.3 Suspicious rows are review signals, not fraud findings

`output/suspicious_listings.csv` (before: 6,103 rows; after correct identity grouping:
5,796 rows) now carries `suspicion_class`, `suspicion_categories`,
`suspicion_triggers`, `suspicion_is_confirmed_fraud=no` and an explicit definition.
The categories separate confirmed invalid evidence, material contradiction, unresolved
evidence, ordinary missing evidence, inactive, unchecked and qualified. They are
multi-label. Primary-class counts: `CONFIRMED_INVALID 441; MATERIAL_CONTRADICTION 914;
UNCHECKED 4,432; ORDINARY_MISSING_EVIDENCE 8; UNRESOLVED_EVIDENCE 1`.
Multi-label category counts: `CONFIRMED_INVALID 441; INACTIVE 307;
MATERIAL_CONTRADICTION 1,355; ORDINARY_MISSING_EVIDENCE 5,796; UNCHECKED 5,471;
UNRESOLVED_EVIDENCE 437` (multi-label counts sum above the 5,796 primary rows). In
particular, 4,432 primary rows are only UNCHECKED and 914 are MATERIAL_CONTRADICTION;
the 5,796 suspicious rows are **not** 5,796 confirmed fraudulent listings. The
selection triggers are retained (risk level, credibility ineligibility, ≥15% price
anomaly, possible duplicate group) but the row explains which trigger applied.

### 8.4 Portal access circuit breaker

`backend/portal_access.py` adds a shared `PortalAccessBreaker` and
`CircuitBreakerScraper` around the budgeted HTTP session:

- default **3 consecutive HTTP 403** responses (`scraper.portal_access_circuit_breaker`)
  trips the breaker; other responses reset the consecutive count;
- after tripping it raises `PortalAccessRestricted` and never issues another request;
- sale acquisition, reference collection, rent refresh, district discovery and detail
  fetching all propagate the stop, preserve checkpoints/partial progress and continue
  to produce the offline diagnostic outputs;
- the run records `portal_access.status=ACCESS_RESTRICTED` and keeps
  `release_status=FULL_REFRESH_PARTIAL` (it would only become full only after a
  permitted, complete network collection). This release gate made **zero** requests, so
  its metadata reports `OFFLINE_RESCORE_NO_NETWORK_REQUESTS`; the historical persistent
  403 condition that caused `FULL_REFRESH_PARTIAL` remains documented in the v3.1.1
  report and the report below.

## 9. Phase H — targeted future evidence collection (not executed)

`output/targeted_collection_plan.csv` is the bounded plan for the top `20`
queue segments. It is scoped to one canonical segment per plan row, requires explicit
network permission, caps every segment at `8` requests (detail-first then up to
two reference then two rental requests; `140` planned requests in
total), and inherits the ACCESS_RESTRICTED stop rule. No nationwide/full KL/Selangor
scrape was started.

The top of the queue (evidence-collection priority, not an investment ranking) is:
`1. Bangsar Hill Park — 2BR · 750-1000 sqft (84.0); 2. Casa Green @ Bukit Jalil — 3BR · 1000-1300 sqft (84.0); 3. Noora — 1BR · 500-750 sqft (84.0); 4. Neu Suites — 2BR · 0-500 sqft (84.0); 5. Symphony Heights (Simfoni Heights) — 3BR · 1000-1300 sqft (84.0)`.

The plan prioritises, in order, missing compatible whole-unit explicit-monthly rentals,
missing unrestricted/dedicated asking-price reference observations, and mandatory
detail evidence for the specific segments only. It does not rescrape existing valid sale
records. Existing gates remain: medium/high rent confidence, at least 3 independent
compatible rents per unit, at least 5 independent compatible rentals per qualifying
segment, at least 5 qualified independent sale units per segment, supported price
reference, fresh matched detail evidence, existing agent concentration controls and
financial plausibility/profitability rules. If access is still denied, stop with this
offline queue and evidence-gap report.

## 10. Validation, tests and isolation

- `.venv/bin/python -m compileall -q backend` — passed.
- `.venv/bin/python -m unittest discover -s backend/tests -v` — **283 tests OK**
  (268-test v3.1.1 baseline retained; 15 new v3.1.2 regression/integration test methods
  covering all 18 mandatory scenarios in `backend/tests/test_v312_evidence_recovery.py`).
  Legacy fixtures/assertions were updated only for the new label vocabulary and to
  mock the new artifact writers in the existing rescore-only no-network test; no test
  was removed.
- Offline rescore: `DEEPSEEK_API_KEY= ... --rescore-only` on copies of `scrape_state.db`,
  `rent_cache.db`, `market_history.db`; verified SHA-256 equality of each copy and its
  source before the run. The original production databases were never written; the
  copies received the run. Output went to the isolated directory
  `/tmp/ryv312_final/output`, then the deliverable artifacts were copied into
  `output/`.
- Source hashes: `scrape_state.db` `0daffafed7a9af409b7fbae8307bca34c57bc28893c9d3788236bbf43aaccabc`;
  `rent_cache.db` `b69d80233b069a2b09f4587faacf4830def39016b0fe15379400633c2a82ff7a`;
  `market_history.db` `c226a737a8eb8238dfe331bc1d4ead1f475a9e093b0c00add4c7536609916c76`.
- Zero portal requests: `--rescore-only` leaves `scraper=None`; the network-scraper
  constructor and DeepSeek client are patched to raise in the regression test.
  Zero paid-AI calls (`DEEPSEEK_API_KEY` empty; `ai.enabled=false` path not reached).
- History: no new qualifying observation (`SUM(qualifying_history_observation)=0` after
  the rescore), no qualifying months. The recovery run is `RESCORE_ONLY`,
  `CALCULATION_ONLY`, `run_kind=calculation_run`.
- Recovery-gap test: deleting historical snapshot rows does not change current
  qualification while the actual evidence dependency (detail cache and sale/rent rows)
  remains present.
- Record counts after this rescore: `17 runs total, 0 qualifying; listing_snapshots 372,371→402,400 (+30,029); project_snapshots 18,522→19,956 (+1,434); segment_snapshots 11,224→12,658 (+1,434); listing_details 379 and verification_cache 57 unchanged`.

## 11. Changed files

Added: `backend/evidence_recovery.py`, `backend/portal_access.py`,
`backend/research_queue.py`, `backend/tests/test_v312_evidence_recovery.py`,
`docs/V3_1_2_EVIDENCE_RECOVERY_REPORT.md` (this file), plus the new output CSVs/JSON
listed in §7.

Changed backend: `config.yaml` (TTL 30, breaker config, research-queue weights),
`config_validation.py` (breaker/TTL/weights validation), `identity.py` (geographic
state, conservative source aliases), `reference_engine.py` (source-population metadata),
`rent_proxy.py` (diagnostic vocabulary, multi-reason exclusions, evidence-aware
freshness, TTL clamp), `verification.py` (cached detail reparse against current
validators), `v3_pipeline.py` (recovery re-entry, re-partition after final evidence,
completeness reconciliation, suspicious classification, research queue/qualified rows),
`scraper.py` (new exports/workbook sheets, metadata distributions, circuit breaker),
`evidence.py` (new audit fields), `excel_export.py` (visible empty-qualified sheet
notes), `discover_districts.py` (breaker propagation), `reference_engine.py`.
Changed tests: `backend/tests/test_rent_proxy.py` (area-unit fixture),
`backend/tests/test_v31_remediation.py` (new rental labels + artifact mocks for the
existing rescore-only no-network test).

## 12. Tested hypotheses

- *“The rent evidence survives in the original rent-cache backups.”* **Rejected.**
  v1/v2 backups contain normalized listings/medians only; no raw price/whole-unit/
  term/frequency/area-unit evidence. 0 of 12,944 recoverable.
- *“The sale backups retain the legacy sale-card payloads.”* **Rejected.** v1/v3.1.1
  backups have no non-null listing metadata/raw card payload for the 25,438 legacy rows.
- *“The cached detail payloads are truly unusable.”* **Rejected.** 18 active payloads
  are fully recoverable with the current validated parsers; original timestamp/hash
  preserved. 26 remain structurally incomplete or mismatched.
- *“The Sunway Geo/TRX differences are legitimate project/segment distinctions.”*
  **Rejected.** They are canonical fragmentation plus a search-scope state vs portal
  listing-region mismatch; both source IDs have a clean 1:1 geography-qualified target.
- *“All display-name matches can be merged.”* **Rejected.** Mapping is restricted to
  one source-ID group, one name, one geography, unique target; same-name other-state
  identities stay distinct.
- *“14,714 SUPPORTED references come from unrestricted or transaction evidence.”*
  **Rejected.** All are acquisition-budget-filtered asking prices; 0 dedicated refs,
  0 transactions.
- *“Fresh timestamps mean the rent cache is usable.”* **Rejected.** All 12,944 rent
  observations are 0–7 days old yet legacy-unverified; freshness now requires usable
  evidence.
- *“standard_monthly_unconfirmed is a signed long-term lease.”* **Rejected.** It is an
  advertisement-level monthly label; no lease duration is invented.
- *“The suspicious rows are confirmed fraud.”* **Rejected.** They split into the
  six evidence-review categories; most are UNCHECKED, some material contradiction,
  only 441 primary confirmed-invalid (including verification/credibility invalid), 307
  inactive etc. (multi-label counts in §8.3).
- *“Pilot evidence can fill the gap automatically.”* **Rejected.** 0 imported; 252
  provenance/identity/freshness/compatibility-valid candidates await an explicit
  operator import decision, with pilot history kept separate.
- *“Offline recovery necessarily produces a positive shortlist.”* **Rejected.**
  Qualified output remains empty; there is no rent or reference evidence that passes
  the gates. We did not lower thresholds or fabricate yields.
- *“A missing historical snapshot row changes current qualification.”* **Rejected**
  (test 18); current evidence dependencies only.

## 13. Confirmed defects fixed

1. Canonical identity fragmentation (`source::<id>` vs state/name) and search-scope
   state overriding portal geographic identity; rent associations invisible to new
   rows. Fixed by audited one-to-one alias mapping and geographic_state.
2. `not_whole_unit` conflated unknown/missing provenance with a confirmed room rental;
   only first failed condition was retained. Fixed with explicit diagnostic taxonomy,
   all-reason counts, and blocking vs non-blocking gaps.
3. `is_project_rent_fresh` trusted a recent search timestamp only; a fresh
   legacy-unverified cache suppressed refresh. Fixed by usable-evidence checks.
4. TTL mismatch: `scraper.rent_cache_ttl_days=31` exceeded
   `data_quality.max_rent_age_days=30`. Set to 30 and clamped.
5. Obsolete `_is_scored` snapshot could hide recovered rows; rent-derived financial
   inputs are now rebuilt/repartitions after evidence recovery. No provisional score
   bypass.
6. Old cached detail payloads were not evaluable by the current mandatory-field gate
   (0 matched); reparse recovers 18.
7. Reference verdicts had no source-population metadata; 14,714 SUPPORTED looked more
   independent than the evidence allows. Added per-row source/budget/age coverage;
   all supported are explicitly acquisition-budget-filtered asking-price corroboration.
8. Completeness denominator bug: 173 included 100 legacy state-blank rows; repaired
   to configured 154 / started 73 / not started 81 / completed 10.
9. Suspicious-row output did not separate evidence states; added reviewer categories and
   confirmed-fraud=false. Max-timestamp-age metadata hid stale/legacy reality.
10. No automatic 403 circuit breaker existed; added conservative shared breaker with
    stop/checkpoint/partial report behavior.

## 14. Unresolved questions / limits

- There is still **no unrestricted (non-acquisition-budget-filtered) dedicated asking
  price reference evidence** in production (`sale_reference_listings=0`); all supported
  reference verdicts are acquisition-only corroboration. A future reference phase must
  collect separate unrestricted observations. This is a real evidence gap, not solvable
  by loosening gates.
- 12,944 legacy rental observations have no recoverable provenance; they remain
  unresolved/never used. Whole-unit, term, frequency and area unit are not inferred.
- 24 rows in `source::15504` carry two project names and remain unaliased for manual
  review; marketing-copy project names are excluded from the queue but retained in the
  identity audit.
- 252 pilot rent observations are verified as candidates for explicit import review,
  but not imported. A future explicit import would need operator approval and a
  separate import audit; pilot history remains isolated.
- 26 active detail payloads remain structurally incomplete or mismatched; 307 detail
  pages are inactive. No detail-only recovery can overcome the absent compatible rent
  evidence.
- The portal's historical persistent 403 condition prevented the required reference and
  production rent phases. This release made zero requests. Release status stays
  `FULL_REFRESH_PARTIAL` until permitted network collection completes those phases and
  all remaining release criteria are satisfied.
- Acquisition-budget truncation cannot be quantified without unrestricted population
  data; material-low/cluster corroboration rules were preserved and not weakened.

## 15. Release disposition

`FULL_REFRESH_PARTIAL` is retained. This is a **fully offline evidence-quality rescue**:
0 network requests, 0 paid-AI calls, 0 new qualifying history observations, 0 qualified
properties/projects, 1,690 → 1,434 canonical project consolidations, 18 genuinely
recovered cached-detail observations, and a useful, explicitly non-investment project
research queue with 20 bounded future collection targets. The qualified outputs remain
empty and clearly labelled with the reason; no unsupported eligibility promotion was
made.
