# Changelog

## v3.1.5 follow-up — 2026-12-17

- Added an optional normal headful-Chrome fetch adapter
  (`backend/browser_fetcher.py`, `backend/browser_fetch_worker.mjs`) after the
  portal began challenging the plain HTTP client while normal Chrome on the
  same Mac loaded the page. A one-page browser canary succeeded (HTTP 200, 27
  listings), but the next three discovery-page requests were HTTP 403 and the
  shared circuit breaker stopped collection. No database state changed.
- `BudgetedScraper` now counts only 2xx/3xx responses as `successes`; HTTP
  403 responses still consume the explicit request budget but are no longer
  reported as successful requests.
- Full suite: **316 tests, OK** (one additional regression).

## v3.1.5 — 2026-12-17

### Fixed (narrow completion-accounting review)

- Reference pagination caps are per-resume additional-page budgets instead of
  a permanent page number: a `CAPPED` reference area can now resume from its
  saved page and reach `COMPLETE`. Unknown total pages and unrecognised
  coverage statuses can no longer be reported as exhaustive/complete.
- Successful fresh rental search coverage (905/1,248 intended projects) is
  separated from compatible rental evidence sufficiency (17/1,248), which is
  reported independently and is not a collection-completion gate.
- Sale/rent freshness is validated over every observation in the snapshot
  scope, not only the newest watermark. `evidence_adequacy.sale_fresh` is now
  false for the production snapshot (4,591 fresh / 25,438 stale sale rows).
- Legacy completed `full` runs are no longer retroactively promoted to
  qualifying history; explicitly stale/calculation-only flags are demoted.
  The rescore records 0 qualifying history observations from 20 runs.
- Added `backend/tests/test_v315_completion_accounting.py` (9 regressions).
  Full suite: **315 tests, OK** (306-test baseline preserved).

### Production outcome

- Portal access remains `ACCESS_RESTRICTED` after 3 consecutive HTTP 403
  responses in the last attempt; no network request was made by this pass.
- Release remains `FULL_REFRESH_PARTIAL`; the preserved compatible checkpoint
  is `20261216T170148Z-acquisition-1774c717` (scope `max_areas=all`). Current
  offline run: `20261217T044348Z-4911277c`. 752 scored /
  64 investment-data-eligible / 0 shortlist / 0 ranked projects /
  0 financial invariant failures.
- New verified SQLite backups: `*.v315-backup-20261217T044326Z.db`.
- See `docs/V3_1_5_COMPLETION_ACCOUNTING.md`.

## v3.1.1 — 2026-12-17

### Added

- Explicit per-field detail evidence states (`MATCHED`, `MISMATCHED`,
  `MISSING`, `NOT_APPLICABLE`) with mandatory fields: observed listing ID,
  project and geographic identity, transaction type, whole-unit price
  semantics, currency, price, validated floor area/unit, bedroom count and
  material layout/unit-type attributes. Missing evidence can no longer become
  `DETAIL_FIELDS_MATCHED` merely because no mismatch was detected.
- Separate `price_reference_status` (`SUPPORTED`, `INDICATIVE`,
  `INSUFFICIENT`, `CONTRADICTORY`) for independent market-price corroboration.
  Material low-price anomalies and suspicious clusters require independent
  observations near the subject price (or transaction evidence) plus
  identity-confirming detail evidence.
- True pilot isolation (`--pilot`): separate state/rent/history databases and
  output directory, configured pilot areas, explicit request budget, capped
  pilot rent scope, no paid AI calls and retained raw payload samples.
- Segment-completion verification allocation: budgets concentrate on a small
  number of reachable segments instead of one request per project.
- Stable collection-generation identifiers, resume compatibility checks
  (search parameters, parser/schema version, purpose, area identity,
  generation), and generation-watermarked purges.
- Historical observation identity fields (sale/rent observation-id hashes,
  source-data hash, collection generation/scope, completeness and
  `is_new_observation`). Repeated rescoring and rent/partial/reference-only
  runs cannot manufacture historical observation months.
- Half-open continuous size bands with gap/overlap validation; non-finite
  areas and non-integral bedroom counts are rejected from segment construction.
- Financial reconciliation invariants and safe spreadsheet export of untrusted
  text.
- v3.1.1 regression suite (`test_v311_release.py`, 26 tests) and positive
  property-guru-style end-to-end fixture (`test_v311_e2e.py`).

### Fixed

- Detail parser now reads floor area and bedroom count from the verified
  PropertyGuru detail-page metatable and `propertyOverviewData` amenities when
  `floorArea`/`listingFeatures` are absent, and validates sqft vs m² and
  structured-vs-displayed area conflicts.
- Missing `statusCode` no longer implies an active listing. Removed, redirected,
  wrong-identity, parser/schema-failure and blocked outcomes are distinct.
- Price regex no longer reads `/month` as the `m` multiplier; malformed comma
  grouping (`RM35,00`), foreign currency (`SGD350,000`), daily/weekly/monthly
  frequencies and rental-term semantics are explicit.
- Rent matching no longer assumes whole-unit status from absence of room
  keywords; monthly whole-unit rental semantics require verified portal
  fields. Tenancy duration is explicitly reported as unconfirmed unless the
  advertisement states a long-term term.
- `reference_engine` excludes `PRICE_CHANGED`, unresolved identity,
  incompatible measurements, conflicts and ambiguous records; transaction
  references require a known recent date; cluster replacements update
  comparable IDs, counts, source kind and penalties consistently.
- Workbooks write formula-prefixed external text as text and audit CSVs are
  sanitized for spreadsheet formula injection.

## v3.1.0 — 2026-12-16

### Added

- Explicit evidence states and one shared investment-data qualification function
  (`backend/evidence.py`): data integrity, semantic price status, project
  identity, opportunity/reference/rent/investment/project-rank eligibility,
  material-review requirement, verification freshness/evidence level and
  eligibility reasons.
- Provenance-aware price parsing (`backend/price_semantics.py`) with supported
  semantic types, currency/payment-frequency validation, k/m parsing, conflict
  detection, payload hashes, source timestamps and parser version.
- Area-unit validation (sqft vs m² conversion only when known) and bedroom raw
  text/status preservation (studio, composite, non-integral, unknown).
- ACQUISITION and MARKET_REFERENCE search purposes; separate
  `sale_reference_listings` storage and `--scrape-reference`.
- Canonical project associations for rent (`rent_observations` +
  `rent_listing_projects`), subject-aware compatible rent estimation and
  confidence thresholds.
- Independent reference engine (`backend/reference_engine.py`) with
  same-project/nearby-project hierarchy, small-sample review, cluster review
  and order-invariant processing.
- Segment-first project ranking (`project_segment_ranking.csv`), unresolved
  opportunity watchlist, qualification reasons, unattractive category,
  agent/source concentration before minimum sample checks and near-median
  representatives.
- Evidence/verification freshness, offline cache restore/expiry, 50/30/20
  verification budget, AI proposed-price separation and validated promotion.
- Retained rent `source_evidence` and persisted validated effective prices
  without losing original advertised values or validated correction metadata.
- Financial tax modes, recurring after-tax cash flow, wealth-creation
  decomposition, loan-schedule reconciliation, capital efficiency, incremental
  fields and legacy bridges.
- Qualified-history semantics, segment snapshots, collection coverage metadata
  and adaptive extra rent pages within a configurable request budget.
- New CSVs: `project_segment_ranking.csv`, `opportunity_watchlist.csv`,
  `market_reference_comparables.csv`, `data_integrity_audit.csv`,
  `rental_match_audit.csv`; workbook sheets for Project Segments, Opportunity
  Watchlist and Data Quality.
- Regression suite `backend/tests/test_v31_remediation.py` covering T01–T78.

### Changed

- `include_price=False` now omits both `minPrice` and `maxPrice`.
- Deduplication no longer collapses identical price/bedroom/area fingerprints;
  only confirmed listing IDs, URLs or reliable physical-unit identifiers merge.
- Rental lookup no longer uses project-wide bedroom/PSF fallback as a qualified
  estimate; unknown bedrooms do not borrow a different bedroom group.
- Credibility is contextual/clause-aware and separates hard flags, unresolved
  semantics, anomalies, scarcity and material review.
- Project ranking uses segments and shared qualification rather than project
  medians selected by credibility alone.
- Net worth defaults to `expected_collected_rent`; the legacy
  `full_contract_rent_conservative` mode is preserved explicitly.
- Top-level `shortlist` is the single shortlist eligibility source; the
  overlapping legacy `ranking.shortlist` configuration is rejected.
- New configuration validation rejects invalid types, ranges, contradictory
  thresholds and weights at startup.
- Resolving units/history now uses only qualifying independent monthly
  observations for historical consistency; historical model versions and
  segment identity must match.
- Workbook audit sheets are capped previews; full audit rows remain in CSV.

### Fixed

- Price/deposit/monthly-instalment/starting-from semantics no longer become
  whole-unit sale prices.
- Reference populations no longer use rejected bait/auction/invalid rows or a
  contaminated cluster as its own market validation.
- Known-agent independence and concentration are enforced before qualification.
- Capped/failed/partial scrapes no longer purge unseen listings or claim
  full-market coverage.
- HTTP blocking/CAPTCHA/timeout/parser failures are `CHECK_FAILED`, not
  `INACTIVE`.
- AI cannot overwrite a price without retained source evidence confirming the
  same listing/unit identity and whole-unit price semantics.
- Legacy rent cache v2 is migrated with raw fields preserved but not
  automatically qualified.

## v3.0.0 — 2026-12-16

- Credibility/fraud-risk engine, selective detail and DeepSeek verification,
  v3 scores, project history and workbook export.
