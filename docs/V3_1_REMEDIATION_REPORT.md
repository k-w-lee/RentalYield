# RentalYield v3.1 — Root-Cause Data Integrity, Valuation and Ranking Remediation Report

**Date:** 2026-12-16  
**Baseline repository state:** `fcc0d13` (v3.0). All changes below are
uncommitted in the working tree.  
**Implementation:** evidence-qualified screening engine, offline deterministic
rescore, SQLite migrations and regression tests.  
**No live market data was fetched or "verified" during the offline rescore.**

## 1. Confirmed original defects

The findings in the request were verified against the actual v3.0 source.
The principal confirmed mechanisms were:

### Price ingestion and search purposes

- `pg_common.build_search_url()` appended `minPrice`/`maxPrice` for every sale
  URL regardless of `include_price`; there was no genuine market-reference
  purpose.
- `pg_common.parse_price()` accepted the first numeric substring from display
  or `gaProduct.price` without confirming currency, payment frequency or
  semantic type (whole-unit, starting-from, deposit, instalment, rent).
- `parse_listing_features()` extracted a number from the area text without
  validating sqft versus square metres.
- `scraper.parse_sale_listing()` accepted missing transaction-type codes and
  `NEW` cards without distinguishing resale, developer starting prices and
  available whole-unit prices. `project_name` was taken from
  `localizedTitle`, and the acquisition budget was the only price universe.
- `deduplicate_listings()` collapsed project/price/bedroom/area fingerprints
  before canonical-unit resolution, and fingerprints contained no geographic
  identity.

### Rent model

- `RentLookup.lookup()` selected same-bedroom medians regardless of subject
  floor area; project-wide PSF fallback could receive medium confidence.
- One rental advertisement could generate a numerical investment estimate;
  unknown bedrooms and studios were not separated; the project-wide median
  was used for unknown bedrooms.
- Rent caches were keyed by project name, `rent_project_listings` used
  `listing_id` as the primary key with `INSERT OR REPLACE`, and a listing
  could be reassigned between projects.
- Rental parsing extracted `property_type` but the cache did not persist it;
  outlier filtering happened at bedroom level without area/layout context;
  evidence counted advertisements rather than independent units.

### Credibility and reference population

- `_robust_comparables()` only applied a price-anomaly penalty when at least
  five comparables remained, so a five-unit project could not provide five
  leave-one-out comparables for any subject.
- The comparable pool was built before all bait-price classifications, so a
  subsequently rejected advertisement could contaminate other units.
- Stale, unchecked and semantically unresolved rows could participate;
  MAD/IQR cannot detect a majority low-price cluster.
- `_unit_representatives()` aggregated price, area and PSF independently,
  potentially constructing an internally inconsistent synthetic unit.
- Rental weakness checks used project-wide `rent_listing_count`;
  `requires_manual_verification` conflated ordinary sparse evidence with
  material unresolved risk.

### Project aggregation and pipeline

- `_unit_representatives()` in `project_ranking` required credibility and
  numerical rent/NW but not complete investment-data quality;
  `min_unit_rent_confidence` was `none`; median gross-yield caps were
  disabled; no live-active requirement existed; qualification used `len(units)`
  before the agent cap; project medians mixed bedrooms/layouts/size segments;
  duplicate representatives were selected by maximum `adjusted_score`.
- Historical series accepted earlier numerical observations without checking
  source freshness, evidence qualification, segment identity or model
  compatibility.
- `v3_pipeline` calculated financials and preliminary rankings before final
  integrity validation; an AI price correction changed effective price and
  financial fields without rebuilding references/credibility; AI confidence
  plus a URL could promote a price; rescore-only snapshots were saved with
  `completed=True`; offline rescore did not consistently restore/expire
  detail evidence.
- Collection code could mark capped keyword searches complete and purge unseen
  listings; coverage metadata was absent.

### Financial model and configuration

- `net_worth.py` removed vacancy from deductible operating costs but still
  taxed full contractual rent; cash-flow and net-worth operating-cost bases
  were inconsistent; cash-on-cash excluded renovation; several required
  decomposition fields and finite-input validation were absent.
- `config.yaml` had overlapping `shortlist` and `ranking.shortlist`
  eligibility sources, no startup validation, and unused/contradictory
  threshold combinations.

## 2. Changed files and functions

### New modules

- `backend/price_semantics.py` — provenance-aware price parsing,
  `parse_price_details()`, `parse_numeric_amount()`, semantic types and
  conflict handling.
- `backend/evidence.py` — evidence states, freshness/evidence levels,
  `qualify_row()` shared by individual and project ranking, `audit_fields()`.
- `backend/reference_engine.py` — independent reference hierarchy, small-sample
  review, cluster diagnostics, duplicate representatives, order-invariant
  reference evidence.
- `backend/segments.py` — stable project/bedroom/layout/type/size-band segment
  identity.
- `backend/config_validation.py` — startup type/range/ordering/weight
  validation and configuration hash.

### Modified production modules

- `pg_common.py`: `build_search_url()` purpose/include_price fix,
  `parse_area_text()`, `parse_bedroom_text()`, `parse_price_details()`,
  price wrapper, feature parsing.
- `identity.py`: stable source-ID preference, `project_identity()`,
  ambiguity support, `possible_duplicate_key()`.
- `rent_proxy.py`: v4 schema/migration, observation/association separation,
  subject-aware `lookup_compatible()`, confidence thresholds, estimator
  comparison, haircut-once, indicative cross-bedroom/area estimates,
  freshness/exclusion reasons, canonical project resolution, retained
  source evidence and layout/furnishing disclosure.
- `credibility.py`: clause-aware multilingual matching, ordered two-pass
  reference rebuild, hard/unresolved/material separation, compatible rental
  evidence, conflict/inactive/price-change handling, consistent unit
  representatives, audit evidence.
- `reference_engine.py` (new, above): reference population and cluster/small
  sample logic.
- `project_ranking.py`: segment-first metrics, shared qualification,
  agent/source concentration before sample minimums, per-unit/median yield
  caps, positive-wealth gates, unattractive/unresolved categories, near-median
  representatives, qualifying-history matching, capital efficiency, bounded
  project scoring and unrounded tie-breaks; ranking-row traceback columns for
  included/excluded sale IDs, compatible rental IDs, price-reference evidence
  IDs and calculation assumptions.
- `ranking_v3.py`: shared eligibility, evidence reason fields, after-tax cash
  flow component value, legacy hard-flag exclusions, shortlist config source.
- `v3_pipeline.py`: final evidence ordering, cached detail restore, AI
  proposal/validation flow, recomputation after accepted corrections, final
  analysis before qualification/ranking, segment/project aggregation, new
  audit outputs, qualified snapshot metadata.
- `verification.py`: evidence levels, freshness statuses, detail-field
  matching, independent AI price validation, cached detail restore, 50/30/20
  detail budget, USER-AGENT consumption.
- `history.py`: v2 schema/migration, run kind/watermarks/coverage/model
  versions/configuration hash/qualifying flag, segment snapshots, qualified
  history queries, raw provenance in snapshot payloads.
- `net_worth.py`: tax modes, expected collected receipts, wealth-creation
  identity, monthly schedule series, loan edge cases, finite-input checks,
  new decomposition fields, legacy bridges, capital efficiency.
- `loan.py`: new sinking/renovation basis, legacy `net_monthly_cash_flow`
  preserved, after-sinking and after-tax-related fields, cash-on-cash
  denominators, stress fields.
- `analysis_columns.py`: tax-mode/renovation/sinking inputs, all new financial
  fields, final prompt refresh without changing ranking state.
- `scraper.py`: provenance persistence and migration (including validated
  price-correction fields), search coverage state,
  separate reference ingestion, rejected raw-card storage, conservative
  deduplication, compatible rent usage, financial field mapping, adaptive
  rental pages, new CSV/workbook outputs, metadata denominators.
- `score.py`: project weight validation and bounded normalisation helper.
- `config.yaml`, `PRD.md`, `readme.md`, `backend/COMMANDS.txt`,
  `CHANGELOG.md`.

### Tests

- New `backend/tests/test_v31_remediation.py` (80 tests covering T01–T78 and
  configuration validity).
- Updated legacy tests only where old contracts were deliberately superseded;
  each update documents the previous and new contract in the test comments.

## 3. Before/after Sunway and TRX evidence

Using the 20-row diagnostic subset supplied in `output/diagnostics/`:

| Evidence | v3.0 diagnostic | v3.1 offline rescore |
|---|---:|---:|
| Diagnostic rows retained in outputs | 20 | 20 |
| Sunway / TRX rows | 10 / 10 | 10 / 10 |
| Qualified rent estimate | Sunway 123k: high (n=5); TRX 4BR: low (n=1); Sunway 350k 1BR: medium PSF fallback | **0** |
| `rent_estimate_eligible` | 20 | **0** |
| `investment_data_eligible` / `project_rank_eligible` | not a v3.1 concept | **0 / 0** |
| `opportunity_eligible` | not a v3.1 concept | 10 (non-inactive) |
| Rejected/material rows | credibility-dependent | 10 (old inactive/detail evidence) |
| Project-rank segments | Sunway #1, TRX #2 | **0 qualified segments** |
| Gross yields invented for TRX 4BR | 85.5% | **missing** (no compatible rent) |

Key individual outcomes:

- **Sunway Geo Residence RM123,000 3BR** (`501310464`): retained in
  `opportunity_watchlist.csv` and `data_integrity_audit.csv`; semantic price
  SUPPORTED, opportunity eligible, but data-integrity/rent/investment/project
  qualification false because transaction type and measurement unit were not
  present in the legacy snapshot and no compatible rent qualifies. No fraud
  verdict was created.
- **Sunway Geo Residence RM350,000 1BR** (`43371204`, previously active):
  remains discoverable as an unresolved opportunity; rent confidence `none`,
  no PSF fallback, no project ranking.
- **TRX Residences five 4BR rows** (`501060566`, `501195213`, `501226615`,
  `501048012`, `501363393`): the former RM42,750 rent from the sole 3,000 sqft
  observation is gone. No compatible rent exists for the 1,184–1,650 sqft
  subjects; gross yield, net worth and project membership are missing rather
  than invented.
- Whole-database scan (not just the diagnostic subset): 13 Sunway and 23 TRX
  sale rows, all opportunity/audit-visible; 0 rent/investment/project-rank
  eligible.

## 4. Before/after ranking statistics

| Metric | v3.0 baseline | v3.1 offline rescore |
|---|---:|---:|
| Sale rows in DB | 26,900 | 26,900 |
| Rows after deduplication | 19,260 | **26,900** (price/bed/area fingerprint collapse removed; possible duplicates reported, not silently merged) |
| Scored sale rows | 17,443 | **0** |
| Unscored sale rows | 1,817 | **26,900** |
| Rent observations in cache | 12,944 | 12,944 migrated; **0** qualify |
| Credibility-eligible (ordering flag) | 18,910 | 26,511 (no longer the ranking gate) |
| Default shortlist candidates | 15 | **0** |
| Project rows exported | 941 (projects with units only) | **1,362** (all projects, including zero-qualified, with reasons) |
| Ranked projects / segments | 637 / not applicable | **0 / 0** |
| Suspicious/rejected rows | 2,884 | 1,214 |
| Cached details restored / active | 379 / 44 | 379 / 44 (28 fields-matched, 16 live-only) |
| Qualifying historical months | “1” completed run | **0 qualifying market observations** |
| Evidence states | not measured | data-integrity-valid 0; opportunity-eligible 26,511; reference-eligible 0; rent-eligible 0; investment-data-eligible 0; project-rank-eligible 0; material-review 877 |

Baseline top rows (v3.0): Sunway Geo Residence #1, typical price RM350,000,
median gross yield 18.52%, NW +RM1,551/month; TRX Residences #2, typical price
RM600,000, median gross yield 85.5%, NW +RM23,692/month. v3.1: no ranked row;
every project/segment is `INSUFFICIENT_EVIDENCE` with exact reasons
(`no_project_rank_eligible_sale_units` or the relevant evidence deficiencies).

This is an intentional, successful outcome: the old rankings were built from
unqualified rents and unverified/stale sale provenance. An empty ranking with
a useful watchlist is preferable to misleading recommendations.

## 5. Test and check results

Commands executed from the project root:

```bash
.venv/bin/python -m unittest discover -s backend/tests -v
.venv/bin/python -m py_compile backend/*.py backend/tests/*.py
```

- **Baseline before changes:** `Ran 161 tests … OK` (52 tests failed to import
  only when the system Python lacked dependencies; the project venv baseline
  was 161 passes).
- **After implementation:** **241 tests, 241 passed, 0 failed, 0 errors**.
- New tests: 80 in `backend/tests/test_v31_remediation.py` (T01–T78 mapped to
  concrete deterministic tests plus configuration validation).
- `py_compile` passed for every production and test module.
- `ruff` and `mypy` are not installed in the available environment, so no
  lint/type-check command could be run. No claim is made that they passed.

## 6. Intentionally changed legacy behaviour

- **Tax default:** `net_worth_5y.tax_model` now defaults to
  `expected_collected_rent`; `full_contract_rent_conservative` reproduces the
  old vacancy/full-rent tax behaviour. Existing net-worth tests were updated
  to pass the legacy mode explicitly.
- **Rent confidence:** one independent compatible unit is `INDICATIVE`, two
  `LOW`; only MEDIUM/HIGH qualify default investment rankings. A singleton no
  longer produces a qualified numerical estimate.
- **Rent fallback:** project-wide bedroom/PSF fallback and unknown-bedroom
  project medians no longer produce qualified estimates. Expanded-area and
  cross-bedroom values are indicative only.
- **Small samples:** 1–4 comparables trigger material review at a 35% below
  implied discount; they no longer pass silently with only a small penalty.
- **Starting-from prices:** treated as UNRESOLVED semantic price evidence
  (watchlist/material review), not automatically hard-flagged bait; they remain
  unqualified until supported.
- **Deduplication:** identical price/bedrooms/area no longer merges distinct
  units. Confirmed duplicate IDs/URLs/unit tokens still merge; possible
  duplicates are reported.
- **Project ranking defaults:** unit rent confidence medium, per-unit and
  median gross-yield caps 15%, three known agents, 40% agent/source share cap,
  five units and five independent compatible rental units, live-active detail
  evidence, positive median wealth creation and 60% positive wealth rate,
  three/six history months. These defaults intentionally empty the old
  provisional rankings on stale data.
- **Historical rescore runs:** old `completed=True` rescore snapshots are now
  `calculation_run` with `qualifying_history_observation=0`. They remain
  logged but do not create market-observation months.
- **Project output:** zero-qualified projects are no longer omitted; the
  project row reports its strongest qualifying segment and the full segment
  table is retained separately.
- **Legacy financial fields:** `net_monthly_cash_flow` keeps its previous
  pre-tax/excluding-sinking meaning; new recurring after-tax and
  including-sinking fields are added and the bridge is explicit.
- **Configuration:** top-level `shortlist` is authoritative; overlapping
  `ranking.shortlist` is rejected. Project score weight
  `median_after_tax_cash_flow` replaces the old cash-flow weight name.
- **Legacy rent cache v2:** preserved and migrated but not automatically
  qualified because whole-unit/frequency semantics were not recorded.

## 7. Migration results

| Database | Migration | Evidence |
|---|---|---|
| `rent_cache.db` | v2 → v4 (v2 → v3 canonical associations, v3 → v4 retained `source_evidence`); v1 reset remains supported | backups `rent_cache.v2-backup-20261216T152235Z.db` and `rent_cache.v3-backup-20261216T155352Z.db`; 12,944 observations, 12,944 associations, 12,944 project-listing compatibility rows; all legacy observations `legacy_v2_unverified` with `whole_unit/frequency = unknown`; second migration call idempotent |
| `scrape_state.db` | added provenance/coverage columns, rejected and reference tables | backup `scrape_state.v1-backup-20261216T152235Z.db`; 26,900 sale rows retained; `sale_rejected_listings` and `sale_reference_listings` present; fresh migration is idempotent |
| `market_history.db` | v1 → v2; run/listing/project/segment metadata | backup `market_history.v1-backup-20261216T152237Z.db`; calculation runs logged with 0 qualifying market observations; listing/project/segment snapshots retained; verification caches preserved |

No missing fields were fabricated. Legacy observations lacking evidence remain
auditable and are not promoted into current qualified statistics.

## 8. Remaining unverified hypotheses and missing evidence

- The checked-in sale snapshot predates v3.1 and lacks transaction-type and
  measurement-unit provenance; `data_integrity_valid` is therefore 0.
- The legacy v2 rent cache lacks whole-unit/long-term semantics; all 12,944
  rows are audit-only until a fresh rent scrape.
- Only 379 cached detail records exist; 44 are active, 28 fields-matched and
  16 live-only. No developer/seller authority, unit availability, signed
  tenancy, occupancy or achievable price has been verified.
- No transaction source (Brickz/JPPH/developer) is integrated. The reference
  engine supports supplied transaction rows but none exist in this repository.
- Only 47/154 state-qualified area entries have sale data; the snapshot is 210
  days old. Reference external-project membership is therefore absent.
- Adaptive extra rent pages are implemented within a request budget; adaptive
  reference-page expansion was not implemented beyond the bounded reference
  scrape option.
- Historical consistency cannot be established: there are zero qualifying
  monthly market observations.
- The Sunway RM123k row and other cheap rows remain unresolved, not declared
  fraudulent; genuine distressed/limited-market opportunities may exist.
- No claim is made about live availability or current asking prices during the
  offline rescore.

## 9. New configuration assumptions and trade-offs

| Setting | Default | Module | Trade-off |
|---|---:|---|---|
| `market_reference.use_acquisition_price_filter` | false | `scraper.py` | Reference includes outside-budget asking prices; acquisition shortlists remain budget-bounded |
| `market_reference.*` minima | 5 same-segment, 3 transactions, 10 external/3 projects, 365d | `reference_engine.py` | Conservative reference confidence; fewer references on small projects |
| `market_reference.small_sample_review_discount_pct` | 35 | `reference_engine.py` | Catches extreme small-sample gaps without fraud verdicts; increases manual review |
| cluster ratios | 0.60 / 1.75 / cross 0.50 | `reference_engine.py` | Flags contaminated clusters; relies on independent evidence; can create review work |
| `data_quality.max_*_age_days` | sale 30, rent 30, detail 14, gap 30 | `evidence.py` / `rent_proxy.py` | Stale data is visible but not qualified; may produce empty results |
| `data_quality.price_disagreement_*` | 1%, RM1,000 | `price_semantics.py` | Rejects material structured/display conflicts; small rounding differences tolerated |
| `rent_matching.area_tolerance_pct` | 20 (indicative 30) | `rent_proxy.py` | Compatible-size matching; excludes unusual layouts from qualified rent |
| rent confidence minima | medium 3 / high 5 independent units | `rent_proxy.py` | Prevents singleton/duplicate-ad overconfidence; more missing estimates |
| `estimator_disagreement_pct` | 15 | `rent_proxy.py` | Conservative estimate when direct and area-adjusted rents disagree |
| `project_ranking.thresholds.min_credible_sale_units` / rentals | 5 / 5 | `project_ranking.py` | Strict coverage; many projects stay unranked |
| `project_ranking.thresholds.min_unit_rent_confidence` | medium | `project_ranking.py` | Low-confidence rent cannot qualify a project |
| `max_unit_gross_yield_pct` / median | 15 / 15 | `project_ranking.py` | Blocks implausible yields; genuine exceptional yields require documented overrides |
| `min_independent_agents` / `max_agent_sample_share` | 3 / 0.40 | `project_ranking.py` | Stops one agent/source dominating a segment; reduces sample size |
| `min_positive_net_worth_rate_pct` / `require_positive_median_net_worth` | 60 / true | `project_ranking.py` | Keeps unattractive projects visible but unranked in wealth ranking |
| `min_snapshots` / `strong_snapshots` | 3 / 6 | `project_ranking.py` / `history.py` | Requires independent qualified history; current snapshot is provisional/insufficient |
| `verification.ai.auto_apply_corrected_price` | false | `v3_pipeline.py` | AI proposals cannot change price without retained matching detail evidence |
| `net_worth_5y.tax_model` | `expected_collected_rent` | `net_worth.py` | Lower tax when vacancy exists; legacy mode retained for reproducibility |
| `net_worth_5y.property_appreciation_percent` | 0 (enforced) | `config_validation.py` / `net_worth.py` | No unverified equity from appreciation |
| `scraper.adaptive_rent_max_pages` / request budget | 3 / 30 | `scraper.py` | Extra rent pages only for promising projects below high-confidence depth |
| `shortlist.*` / no `ranking.shortlist` | top-level only | `config_validation.py`, `ranking_v3.py` | Removes contradictory eligibility sources |

All percentages/ranges/ordering/weights are validated at startup. Thresholds
are screening assumptions, not statistical probabilities.

## 10. Instructions for genuinely fresh market observations

1. **Back up databases** (or rely on the automatic timestamped backups created
   before schema migration). Never delete the `.v1/v2-backup-*.db` files.
2. **Full sale acquisition scrape** from the project root:
   ```bash
   .venv/bin/python backend/scraper.py --verbose
   ```
   Optionally collect separate market-reference observations:
   ```bash
   .venv/bin/python backend/scraper.py --scrape-reference --verbose
   ```
3. **Fresh rent observations** (project searches, direct keyword pages,
   adaptive extra pages within budget):
   ```bash
   .venv/bin/python backend/scraper.py --skip-sale --refresh-rent --verbose
   ```
   A full run performs both sale and rent refreshes.
4. **Detail verification (network, budgeted):**
   ```bash
   .venv/bin/python backend/scraper.py --rescore-only --verify-shortlist
   ```
   This restores fresh cached detail evidence first, then fetches budgeted
   detail pages and only calls DeepSeek where deterministic ambiguity remains.
   `DEEPSEEK_API_KEY` is optional; absent keys degrade to deterministic results.
5. **After a fresh scrape**, check:
   - `output/run_metadata.json` — `sale_scraped_at`, sale age, area coverage,
     evidence-state counts, `evidence_coverage`, `configuration_hash`;
   - `output/data_integrity_audit.csv` — `transaction_type_status`,
     `area_unit_status`, semantic/reference/rent/eligibility reasons;
   - `output/opportunity_watchlist.csv` — unresolved but not invalid rows;
   - `output/project_segment_ranking.csv` — segment qualification reasons and
     historical months;
   - `output/project_history.csv` — only qualifying independent monthly
     observations (requires at least three fresh monthly observations for
     historical ranking).
6. **Do not lower safety/evidence thresholds to populate a top-20/project
   table.** If qualified projects cannot be established, keep the shortlist
   empty and use the watchlist/audit outputs to plan verification. Do not
   interpret advertisement volume as occupancy or a signed tenancy. Do not
   treat asking prices as transactions or valuations.

## 11. Output verification status

The final offline rescore completed with exit code 0 (run
`20261216T155948Z-23d5e96b`, configuration hash `9b47d2162532bfd3`) and
generated:

- header-only `all_sales_listings.csv` and `top_shortlist.csv` (0 qualified rows);
- 26,900 `unscored_sales_listings.csv` rows with explicit missing-evidence flags;
- 1,362 `best_project_ranking.csv` and `project_segment_ranking.csv` rows, all
  unranked with deficiency reasons;
- 26,511 `opportunity_watchlist.csv` rows;
- 26,900 `market_reference_comparables.csv`, `data_integrity_audit.csv`,
  `rental_match_audit.csv` and `verification_audit.csv` rows;
- 1,214 `suspicious_listings.csv` rows;
- header-only `project_history.csv` (0 qualifying market-observation months);
- refreshed `all_rentals_listings.csv`, `area_progress.csv`, workbook and
  `run_metadata.json`.

The workbook audit sheets are capped previews (2,000 most relevant rows) to
keep the workbook practical; the CSV audit files are complete.
