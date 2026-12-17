# RentalYield v3.1.1 — Final Code Review, Release Gates and Data Collection Report

**Date:** 2026-12-17 (Asia/Kuala_Lumpur)  
**Baseline commit reviewed:** `016a9a8cee97143b546b13c43b733f8ece36067f`  
**Follow-up code commit:** `9224804` (plus two uncommitted performance fixes; see §11).  
**Implementation state:** v3.1.1 patches in the working tree; two uncommitted follow-up performance fixes are described in §11.  
**Configuration hash (v3.1.1, including run caps):** `3a60ade7c542e653`  
**Final release status:** `FULL_REFRESH_PARTIAL`  
**Final offline export:** run `20261216T183238Z-021cc364`, mode `RESCORE_ONLY`, evidence coverage `CALCULATION_ONLY`; output metadata `2026-12-16T18:41:27Z`

> The offline release gate and the controlled pilot passed. The full KL/Selangor refresh was attempted but the portal began returning persistent HTTP 403 responses after 56 of 154 areas. The crawl was stopped rather than retried or bypassed. Reference observation collection and the production rent refresh did not run. The follow-up offline qualification/export on the partial production snapshot has now completed (see §11): it produced no scored or qualified row, preserved **0** qualifying market-observation months, and leaves the release status unchanged at `FULL_REFRESH_PARTIAL`.

## 1. Original and additional defects

### Confirmed original defects (review items)

1. **P0.1 detail evidence promotion:** `DETAIL_FIELDS_MATCHED` could be set from an active page plus an empty mismatch list. Missing mandatory detail attributes were not represented. `statusCode` defaulted to `ACT`, missing detail geography was not required, detail price used a scalar assumption and detail area units were not validated.
2. **P0.2 independent price qualification:** `price_reference_status` did not exist; a same-project five/six-unit median could validate itself, reference eligibility did not require SUPPORTED identity or exclude PRICE_CHANGED, transaction recency accepted unknown dates and cluster replacement left stale comparable IDs/counts.
3. **P0.3 parsing semantics:** the `k/m` suffix regex could match the start of an ordinary word (`RM2,000/month` became billions), comma validation was incomplete, currency was not tied to the matched amount, frequencies/terms were implicit, and whole-unit rental status could be inferred from absence of room keywords.
4. **P1.1 pilot isolation:** `--max-areas`/`--area` bounded only the sale scrape while rent could process the entire production database; there was no isolated database/output switch, hard request budget or CLI contradiction guard.
5. **P1.2 verification allocation:** selection spread requests across many projects, making the five-unit project minimum unreachable; retries/extra IDs were not bounded by one total budget; rent page adaptation used total advertisement counts.
6. **P1.3 history independence:** `run_id` and "mode != rescore" were over-used as observation proof; sale/rent observation hashes, collection generation, scope, completeness and independent refresh were not recorded.
7. **P1.4 resume integrity:** completed areas could be skipped without validating search parameters/parser version/generation; resume purges used the current invocation cutoff; legacy completed state could be resumed as fresh.
8. **P2.1 size bands:** inclusive bands left decimal boundary values (499.5, 749.5, 999.9) unassigned.
9. **P2.2 financial/export invariants:** there was no final reconciliation guard, and spreadsheet export did not force formula-prefixed untrusted text to text.

### Additional defects found while implementing/testing

- Real PropertyGuru detail pages frequently omit `floorArea` and `listingFeatures`; the area is in `detailsData.metatable` ("… sqft floor area") and `propertyOverviewData.propertyInfo.amenities`. The first pilot exposed this as 40/40 details missing floor area and unit. The parser was extended to read those verified structured fields and validate sqft/sqm and structured-vs-displayed conflicts.
- Bedrooms can likewise be present only in the detail-page `Beds` amenity. Added with studio support.
- The pilot exposed a verification-allocation bug: even with a known budget, round-robin selection spent one request per segment. The allocator now concentrates requests on a small number of reachable segments before filling individual/QC allocations.
- The pilot exposed that an extreme low price could be labelled SUPPORTED by a high external benchmark plus detail evidence. A high benchmark only proves the price is anomalous. v3.1.1 now requires independent observations near the subject price (or transaction evidence) plus identity-confirming detail evidence for material anomalies/suspicious clusters.
- `rent_proxy` did not preserve `rental_term_status`; the v4→v5 rent schema migration now produces a recoverable backup.

## 2. Changed modules/functions

- `backend/verification.py`
  - Explicit detail field states and `detail_field_evidence()`; mandatory fields and reasons.
  - `extract_listing_detail()`: status/outcome distinction (removed/redirected/wrong identity/parser failure/blocked), detail price via `parse_price_details`, area from metatable/amenities, bedroom amenities, structured/display area conflicts, geographic identity retained from the detail page only.
  - `apply_detail_results()` recomputes states (idempotent; cached incomplete evidence cannot be promoted).
  - `select_detail_candidates()` segment-completion allocation, hard-reject exclusion, strict total budget including extra IDs.
  - `fetch_details()` request-count budget covering retries, request/evidence statistics, global budget break.
  - `validate_price_correction()` requires all mandatory fields matched and a sale-currency whole-unit price.
- `backend/evidence.py`
  - Removed the timestamp/empty-mismatch evidence-level fallback.
  - Added `price_reference_status()` with SUPPORTED/INDICATIVE/INSUFFICIENT/CONTRADICTORY, material-anomaly and cluster corroboration rules, supporting-observation counts.
  - Structural checks for finite price/area, validated area units, integral known/studio bedrooms, residential whole-unit property type/layout.
  - Financial reconciliation invariants; future timestamps are not fresh; missing detail timestamps cannot be ACTIVE; audit fields extended.
- `backend/price_semantics.py`
  - Word-boundary suffix/prefix parsing, strict comma grouping, per-amount currency validation, daily/weekly/monthly/one-time frequencies, rental-term status, rental-specific disagreement tolerances, verified PropertyGuru RENT schema handling.
- `backend/reference_engine.py`
  - `_reference_candidate_ok()` requires SUPPORTED identity, MYR, validated area units, excludes PRICE_CHANGED/conflicts.
  - Always keeps independent external evidence; supporting-near-price counts; transaction dates must be known and recent; transaction references not overwritten by asking references; conflict reporting.
  - Cluster replacement updates comparable IDs/counts/source kind/penalty consistently.
- `backend/rent_proxy.py`
  - Positive whole-unit evidence (property type + integral bedrooms + validated area), rental term status, explicit-monthly handling, duplicate-unit semantics, schema v5 with v4 backup, `rental_term_status` audit column, unit-address-tolerant project matching.
- `backend/scraper.py`
  - Pilot paths/budget/no-AI/capped rent scope; CLI contradiction guards; `--pilot`, `--request-budget`, database/output overrides, per-area sale/reference caps and rent-project cap.
  - Stable collection generations, resume compatibility, generation-watermarked purge, capped-depth resume handling, retained raw samples, safe CSV cell sanitization.
  - Persistent-blocking stop is manual/operator-visible (the v3.1.1 run stopped after 38 HTTP 403 responses).
- `backend/history.py`, `backend/v3_pipeline.py`
  - Observation-id/sale/rent hashes, source-data hash, generation/scope, completeness, new-observation flag; accurate RESCORE_ONLY/RENT_ONLY/REFERENCE_ONLY/PILOT/PARTIAL/FULL modes.
  - Config-hash and model-version compatibility in history application; verified-only monthly history.
- `backend/segments.py`, `backend/config_validation.py`
  - Half-open continuous bands with gap/overlap validation; new pilot/reference/anomaly/rental-discrepancy/cap configuration validation.
- `backend/project_ranking.py`
  - Configuration-hash history compatibility guard.
- `backend/excel_export.py`
  - Formula-prefixed untrusted text written as text (`data_type='s'`).
- Tests: `backend/tests/test_v311_release.py` (26 tests), `backend/tests/test_v311_e2e.py` (1 positive production-path fixture); existing fixtures updated only where the superseded strictness required evidence the old fixtures omitted.

## 3. Test results

Final offline run:

```
python -m unittest discover -s backend/tests -v
Ran 268 tests in 20.60s
OK
```

- Passed: **268**
- Failures: **0**
- Errors: **0**
- Baseline: 241 passing tests; v3.1.1 adds 26 regression tests and 1 positive end-to-end test.
- `python -m compileall -q backend`: success (no syntax errors).
- No lint/type checker is installed in the repository environment.

### Release Gate 1 — offline validation

- Safe copies of the migrated legacy databases were used (production databases were not modified by this gate).
- Migrations succeeded: rent cache v4→v5 with `rent_cache.v4-backup-*.db`; history v2→v3 with `market_history.v2-backup-*.db`; scrape-state schema migration without data loss.
- Offline rescore: **26,900** acquisition rows, **0** scored, **0** default shortlist, **0** qualified project segments, **0** ranked projects, **26,511** opportunity-watchlist rows, **1,214** suspicious rows.
- **No** qualified TRX 85.5% yield and **no** qualified Sunway RM123k anomaly from legacy data.
- History: 16 runs, **0** qualifying market-observation months; rescore/rent/partial/reference modes cannot establish history.
- No unexpected network access during the offline gate.

## 4. Positive end-to-end fixture

`backend/tests/test_v311_e2e.py` uses only synthetic raw PropertyGuru-style search/rent/detail payloads and temporary databases. It runs the production path: parsing → persistence → identity/unit resolution → compatible rent matching → independent references → financials → detail verification → eligibility → segment/project aggregation → CSV/workbook export.

Result: **passed**. The fixture has 8 independent sale units (plus duplicates), 5 independent compatible rents, 12 independent reference observations across 3 projects, 3+ agents, transaction/whole-unit fields and fresh observations. Assertions that passed:

- a genuine individual opportunity qualifies;
- the credible project segment qualifies and appears in Best Projects;
- financial gross-yield/wealth identities reconcile;
- every shortlisted row has reference and rent traceback;
- a duplicate rent unit and an oversized 4BR rental do not inflate counts;
- a cheap fake-price cluster, auction reserve, deposit-only ad, wrong-project detail, missing-detail unit and duplicate ads remain invalid/unresolved and do not contaminate the valid project;
- re-running the same observations creates **no** new qualifying historical observation;
- workbook/CSV outputs are written.

## 5. Pilot conversion funnel (isolated pilot; no paid AI)

Pilot scope: Selangor::Sunway, Kuala_Lumpur::KL City Centre, Selangor::Petaling Jaya. Source-schema checks confirmed PropertyGuru detail areas/bedrooms can be recovered from structured detail fields after the parser fix.

| Stage | Count |
|---|---:|
| Sale raw cards encountered (fetched pages) | ~300 |
| Sale cards parsed | 298 |
| Sale cards rejected at ingestion | 2 |
| Price semantics SUPPORTED / UNRESOLVED / INVALID | 297 / 1 / 0 |
| Validated sqft area units | 298 / 298 |
| Canonical project identity SUPPORTED | 298 / 298 |
| Unique physical-unit evidence | 295 (3 duplicate ads merged) |
| Rent-eligible compatible estimates | 101 |
| Rent confidence HIGH / MEDIUM / INDICATIVE / LOW / NONE | 88 / 13 / 21 / 6 / 169 |
| Independent price-reference SUPPORTED / INDICATIVE / INSUFFICIENT / CONTRADICTORY | 116 / 60 / 117 / 5 |
| Detail pages fetched / explicitly ACTIVE | 72 / 72 |
| Detail fields fully matched | 68 |
| Fully qualified investment units | 25 |
| Qualified project segments (wealth-ranked) | 0 |
| Data-qualified but unattractive project segments | 3 |
| Default shortlist candidates | 1 |

Primary rejection reasons: detail not fetched within the pilot budget (`evidence_level_search_card_only`, `verification_freshness_not_checked`, 226 rows), no compatible rent estimate (`rent_estimate_not_qualified`, 197), independent reference not sufficient/indicative (177), stale rent/observation gap (170), material review required (26), and hard evidence flags/rejected credibility (10–14). The single shortlisted pilot unit was Sunway Geo Residence listing `502492948` (RM423,200, 829 sqft, 2BR, detail fields matched, high-confidence rent, supporting independent low-price observations); it carries `CRITICAL` risk due a 61% price anomaly and is **not** a project qualification.

### Pilot manual sample inspection

- **Qualified ordinary:** Sunway Geo Residence `502492948` — detail page confirms listing ID, project, Selangor geography, 2BR, 829 sqft, MYR 423,200 whole-unit price, sale transaction type; 8 same-project comps plus 28 external comparable observations (15 projects); 3 external observations in 3 projects within ±25% of subject PSF plus detail evidence supported the material anomaly. Still named a manual-verification candidate, not a guarantee.
- **Legitimate-looking unresolved:** detail pages with missing mandatory card fields (3 studio rows with card bedrooms absent) remain `LIVE_PAGE_ONLY`; starting-from price `41114698` ("SUNWAY from RM3xxk") remains unresolved semantics.
- **Suspicious low-price:** The Face Suites listing `42879120` had "Free RM300k Cashback"/ROI marketing and a 56% anomaly; it was excluded by cluster/material review, not labelled fraudulent.
- **Rejected rental observations:** 130 of 434 rental observations had `whole_unit_status=unknown`; 92 had unknown area units; all 434 had `rental_term_status=standard_monthly_unconfirmed` (monthly whole-unit advertisement semantics established, signed tenancy not established). No tenancy duration was invented.

## 6. Request/API usage

- **Pilot main collection:** 95 of 120 permitted portal requests; 0 paid AI calls; no DeepSeek key sent. Three detail-only re-verification passes used 60, 72 and 72 requests (budget caps 60/80/80).
- **Full refresh attempt (final partial generation):** 20 district-discovery page requests per invocation plus 218 acquisition page requests across the surviving generation; 56 of 154 areas attempted (9 COMPLETE, 34 CAPPED, 12 FAILED, 1 CONFIRMED_ZERO_RESULT). Reference requests: **0** (phase not reached). Production rent refresh: **0** (phase not reached). Paid AI calls: **0**.
- The crawl was stopped after 38 HTTP 403 responses across consecutive areas; no access-restriction bypass was attempted.

## 7. Blocked/partial release gate reasons

- **Release Gate 1:** passed.
- **Release Gate 2 (pilot):** passed for pipeline/detail/parser behavior; it legitimately produced no wealth-ranked project segment because the only positive-wealth individual candidate was in a 2BR segment with fewer than five qualified units and the data-qualified segments had negative median wealth creation.
- **Release Gate 3 (full refresh):** **partial**. Persistent HTTP 403 blocking from the portal stopped the crawl. Per-area depth caps and the rent-project cap were applied to keep the run bounded and honest. Reference collection and rent refresh did not complete. The follow-up offline export (§11) has now been regenerated from the partial data; it has 0 scored rows, 0 qualified projects/segments and an empty shortlist. This is why the status is `FULL_REFRESH_PARTIAL`, not `FULL_REFRESH_COMPLETED`.

## 8. Before/after ranking statistics

| Snapshot | Scored | Default shortlist | Ranked projects | Qualified segments | Opportunity watchlist | Suspicious |
|---|---:|---:|---:|---:|---:|---:|
| v3.1 baseline legacy output | 0 | 0 | 0 | 0 | 26,511 | 1,214 |
| v3.1.1 offline gate (same legacy data) | 0 | 0 | 0 | 0 | 26,511 | 1,214 |
| v3.1.1 isolated pilot | 101 | 1 | 0 | 0 | 288 | 71 |
| v3.1.1 partial fresh production database, final rescore (2026-12-17) | 0 | 0 | 0 | 0 | 29,588 | 6,103 |

The final rescore used 30,029 acquisition rows stored in the partial fresh production database (3,129 net increase vs legacy 26,900; 4,235 parsed in surviving generation); all 30,029 were unscored because no rent estimate qualified. No newly collected history observation was created: the production history has 16 completed runs (15 prior runs plus the final `RESCORE_ONLY` calculation run), all non-qualifying, and there are **0** qualifying market-observation months.

## 9. Current Sunway Geo / TRX outcomes

- **Legacy offline gate:** no qualified Sunway Geo or TRX row; both remain unresolved or rejected with reasons (`area_measurement_unit_unresolved`, `transaction_type_unresolved`, `evidence_level_search_card_only`, `price_reference_insufficient`, stale sale observations, no compatible rent). This is the expected conservative outcome and not evidence that the data is healthy.
- **Pilot:** TRX Residences had 1 acquired 4BR row with no compatible rent (`rent_confidence=none`, search-card-only evidence); it is unresolved. Sunway Geo had one evidence-qualified individual unit (`502492948`) as described above; its project segment did not qualify because only 2 of the 3 2BR sales were detail-qualified and the project minimum is 5.
- **Final partial-generation rescore (2026-12-17, run `20261216T183238Z-021cc364`):** no Sunway Geo or TRX row is qualified. `Sunway Geo Residence` has 19 rows (14 risk LOW, 5 CRITICAL; 14 opportunity-eligible; 0 rent- or investment-data-eligible) and `TRX Residences` has 23 rows (18 LOW, 5 CRITICAL; 18 opportunity-eligible; 0 rent- or investment-data-eligible); all 42 are unscored with `no compatible medium/high rent estimate`. The RM123,000 Sunway Geo listing `501310464` (1,200 sqft, 3BR; 69.85% positive price anomaly) is `SMALL_SAMPLE_INDICATIVE`/`INSUFFICIENT`, material-review flagged (`small_sample_price_discrepancy`), search-card-only and not qualified. The earlier pilot candidate `502492948` is also unqualified (`price_reference_status=INSUFFICIENT`, material review required, no rent). The largest positive price anomaly in the 30,029-row partial snapshot is Montena listing `501119042` (RM171,000, 657 sqft; 71.05%), also `INSUFFICIENT` with 0 supporting external comparables and no qualified rent. 272 rows have a positive price anomaly ≥50%; none is `investment_data_eligible`, and no gross/net yield is computed (0 rent-eligible rows), so no high-return shortlist row exists.

## 10. Evidence coverage and remaining unresolved hypotheses

- Pilot coverage: 298 acquisition rows (295 unique units), 72 detail pages fetched/matched 68, 294 reference observations, 434 rental observations across 20 projects. Detail budget and capped acquisition pages are the main reason 226 rows remain search-card-only.
- Full partial coverage: 56/154 state-qualified areas attempted; 34 capped, 12 failed on persistent HTTP 403, 9 complete, 1 confirmed zero. After the 2026-12-17 offline rescore: `evidence_coverage=CALCULATION_ONLY`; 30,029 acquisition rows, 0 `sale_reference_listings`, 12,944 rent observations (existing cache, not refreshed), and `areas_with_sale_data=65/154`. Detail counts: 351 checked (44 active, 307 inactive, 0 fetch_failed); evidence levels: 29,985 SEARCH_CARD_ONLY and 44 LIVE_PAGE_ONLY (no detail-fields-matched row). Price-reference statuses: SUPPORTED 14,714, INSUFFICIENT 14,763, CONTRADICTORY 444, INDICATIVE 108. `rent_estimate_eligible=0` and `investment_data_eligible=0`.
- Remaining hypotheses/limitations:
  1. Portal HTTP 403 blocking prevented a complete acquisition refresh and all reference/rent refresh; a future run should retry later with a larger per-area depth only after access is stable.
  2. Signed tenancy/occupancy and achieved transaction prices are never established by these advertisements.
  3. Three pilot studio detail rows still have missing mandatory card bedrooms; they remain unresolved.
  4. Project ranking is empty in the pilot partly because no segment had five independently detail-qualified units with positive median wealth creation; no quality gate was relaxed to fill it.
  5. The follow-up offline export was rebuilt from the partial generation on 2026-12-17; it still must not claim a completed full refresh. Reference and rent phases must be completed by a real network collection before the status can change.

## 11. Follow-up offline qualification/export (completed 2026-12-17)

The transferred production snapshot (code commit `9224804` plus the two uncommitted performance fixes below) was rescored offline on 2026-12-17:

- **Source sanity:** `scrape_state.db` had **30,029** `sale_listings` rows and its only/latest collection generation was `20261216T170148Z-acquisition-1774c717` (`max_areas=all`, acquisition, completed=0). `rent_cache.db` had **12,944** `rent_observations` rows (also 12,944 `rent_listing_projects`); `sale_reference_listings` was **0**.
- **Environment / validation:** fresh `.venv` (Python 3.11.6) with `requirements.txt`; `compileall` passed; `python -m unittest discover -s backend/tests` ran **268 tests, OK** (0 failures/errors). `DEEPSEEK_API_KEY` was set to an empty string for every rescore invocation.
- **Command:** `DEEPSEEK_API_KEY= .venv/bin/python backend/scraper.py --rescore-only` (no `--resume`, no network flags). The log begins at `Phase D/E`; no Phase A/B/C, HTTP request, retry or 403 line appeared. The `--rescore-only` path leaves `scraper=None`; no HTTP client is created. Elapsed wall time: 08m54s (02:32:35–02:41:29 Asia/Kuala_Lumpur).
- **Recovery note:** the copied `market_history.db` failed `PRAGMA quick_check` (btree errors in `listing_snapshots` and `project_snapshots`) and a `GROUP BY run_id` aborted with `database disk image is malformed`. A read-only `sqlite3 .recover` produced a copy that passed `integrity_check`. All **15** existing runs, **9,534** segment snapshots and **0** qualifying months were preserved. Recovery retained **342,342** listing snapshots (the damaged file reported 342,380) and **16,832** project snapshots (reported 16,838): 38 listing-snapshot rows and 6 project-snapshot rows were not restored (one lost-and-found project row is retained in `lost_and_found`). All affected snapshots belong to earlier non-qualifying calculation runs; no qualifying history or reference rows were affected, and no data was fabricated. The original copy is retained as `market_history.corrupt-original-20261216T174249Z.db`. The final post-rescore DB has 16 runs (15 preceding + one new rescore); no aborted attempt remains in the final DB.
- **History before/after:** `SELECT COUNT(*), SUM(qualifying_history_observation) FROM runs` → **15, 0** before and **16, 0** after. The new run is `20261216T183238Z-021cc364`: `mode=RESCORE_ONLY`, `evidence_coverage=CALCULATION_ONLY`, `run_kind=calculation_run`, `qualifying_history_observation=0`, `is_new_observation=0`, `configuration_hash=3a60ade7c542e653`, `evidence_completeness=PARTIAL:completed=10/173,capped=34,failed=12`. `run_metadata.json` links this run (`v3.run_id`) and records `v3.evidence_coverage=CALCULATION_ONLY`; the linked `runs` row carries the mode (`run_metadata.json` has no standalone mode field). No new qualifying history or reference rows were created (`sale_reference_listings=0` before and after; acquisition **30,029** and rent **12,944** rows unchanged).
- **Row counts (pre → post):** `listing_snapshots` 342,342 → **372,371** (+30,029), `project_snapshots` 16,832 → **18,522** (+1,690), `segment_snapshots` 9,534 → **11,224** (+1,690). `listing_units` 30,973, `unit_registry` 30,416, `listing_details` 379 and `verification_cache` 57 unchanged.
- **Final evidence / funnel:** **0 scored**, **30,029 unscored**, **0 shortlist-eligible**, **0 default shortlist eligible**, **0 ranked projects**, **0 ranked segments**, **1,690 project/segment rows**, **29,588 opportunity-watchlist rows**, **6,103 suspicious rows**. `credibility_eligible=29,588`; risk LOW 28,367 / MEDIUM 773 / HIGH 272 / CRITICAL 617. Evidence states: `data_integrity_valid=4,317`, `opportunity_eligible=29,588`, `price_reference_eligible=4,267`, `rent_estimate_eligible=0`, `investment_data_eligible=0`, `project_rank_eligible=0`, `material_review_required=1,188`; `accepted_price_corrections=0`. Details: 351 checked (44 active, 307 inactive, 0 fetch_failed); evidence levels 29,985 SEARCH_CARD_ONLY and 44 LIVE_PAGE_ONLY. Price-reference statuses: SUPPORTED 14,714, INSUFFICIENT 14,763, CONTRADICTORY 444, INDICATIVE 108. Rent confidence is `none` on all 29,794 rows carrying a rent confidence; 0 rows have compatible rent.
- **Traceback / financial checks:** all **14,714** `price_reference_status=SUPPORTED` rows have both non-empty `comp_listing_ids` and `comp_unit_ids`; `comparable_count` matches the ID count for all 30,029 reference rows. There are **0** rent-eligible or investment-data-eligible rows and the shortlist is empty, so no qualified row exists to require a shortlist-level traceback. No scored row exists and no gross/net yield, net-worth or wealth-creation fields are populated; the financial-identity gate therefore admits **0** rows (it was not relaxed).
- **Output freshness (UTC, all after rescore start 18:32:35Z):** `top_shortlist.csv` 18:40:23Z; `best_project_ranking.csv` 18:40:23Z; `project_segment_ranking.csv` 18:40:24Z; `opportunity_watchlist.csv` 18:40:24Z; `market_reference_comparables.csv` 18:40:26Z; `data_integrity_audit.csv` 18:40:27Z; `rental_match_audit.csv` 18:40:28Z; `verification_audit.csv` 18:40:30Z; `rental_yield_v3.xlsx` 18:41:26Z; `run_metadata.json` 18:41:27Z (`generated_at=2026-12-16T18:41:27Z`). Also refreshed: `all_sales_listings.csv`, `unscored_sales_listings.csv` (30,029 rows), `suspicious_listings.csv`, `all_rentals_listings.csv`, `area_progress.csv`, `project_history.csv`. None was committed.
- **Release status:** remains **`FULL_REFRESH_PARTIAL`**; reference collection and the production rent refresh were not run and still require a real network collection.
- **Performance fixes (uncommitted):** `backend/reference_engine.py` memoizes the pure `_reference_text_excluded` text classification (`lru_cache(maxsize=65536)`), removing repeated regex work in the quadratic reference scans; `backend/excel_export.py` uses `enumerate(rows, 2)` instead of calling openpyxl's O(cells) `sheet.max_row` once per row. Both were revalidated with compileall + 268 tests and do not alter qualification rules or results.

## Follow-up output fetch prompt (portable across machines)

The repository is portable, but the production SQLite databases are
`.gitignore`d (`*.db`) and the virtual environment is also ignored. A machine
that only runs `git clone` will **not** have `scrape_state.db`, `rent_cache.db`
or `market_history.db`. Copy those three production database files (and
optionally the `output/` backup) separately before running this prompt.

Give the next agent this machine-independent prompt:

```text
You are continuing RentalYield v3.1.1 on a different machine. Work from the
repository root (the directory containing backend/scraper.py and
docs/V3_1_1_RELEASE_REPORT.md). Never hardcode /Users/... paths.

The current code commit is fa7b354 (or a descendant). Inspect `git status`
first and do not discard user changes.

1. Environment
   - Use the repository's .venv if present. Otherwise create it and install
     requirements.txt (python3 -m venv .venv; then the venv pip from
     requirements.txt). Use the venv's python consistently:
     .venv/bin/python on macOS/Linux or .venv\Scripts\python.exe on Windows.
   - Set DEEPSEEK_API_KEY to an empty string in the process environment so the
     paid AI client cannot activate.

2. Inputs (STOP and report if any are missing)
   - The following local, gitignored files must be the transferred production
     copies in the repository root (or pass their locations explicitly with
     --state-db, --rent-db, --history-db and --output-dir):
       scrape_state.db, rent_cache.db, market_history.db
   - Sanity-check that scrape_state.db contains roughly 30,029 sale rows and
     the latest collection generation starts with 20261216T170148Z. If it
     looks like the older legacy 26,900-row database, stop and confirm which
     copy the operator intended.
   - Do NOT substitute the pilot/ or release_gate/ databases as production.
   - Confirm no other scraper process is running. Optionally make timestamped
     copies of the three databases and output/ before the rescore.

3. Offline validation (no network)
   - <venv-python> -m compileall -q backend
   - <venv-python> -m unittest discover -s backend/tests
     Expected: 268 tests, OK, 0 failures/errors.

4. Final offline qualification/export (no network, no paid AI)
   - Run exactly:
       DEEPSEEK_API_KEY= <venv-python> backend/scraper.py --rescore-only
     (on PowerShell: $env:DEEPSEEK_API_KEY=""; then the same command)
   - This command must not print Phase A/B/C and must not create an HTTP
     scraper. Do not use --resume. Do not fetch PropertyGuru. Do not bypass
     any portal 403/blocking.

5. Verify before/after
   - Record pre/post counts from market_history.db:
     SELECT COUNT(*), SUM(qualifying_history_observation) FROM runs;
     Qualifying history must remain 0 months. The new run must be mode
     RESCORE_ONLY / non-qualifying.
   - Record acquisition/reference/rent row counts and the new
     evidence_coverage/mode from run_metadata.json.
   - Verify these files were regenerated:
       output/top_shortlist.csv
       output/best_project_ranking.csv
       output/project_segment_ranking.csv
       output/opportunity_watchlist.csv
       output/market_reference_comparables.csv
       output/data_integrity_audit.csv
       output/rental_match_audit.csv
       output/verification_audit.csv
       output/rental_yield_v3.xlsx
       output/run_metadata.json
   - Check that reference/rent traceback is present for every row that
     qualifies, financial identities reconcile, and no new qualifying history
     or reference rows were fabricated.
   - Inspect Sunway Geo, TRX and any unusually high-return rows; report their
     outcome. Never relax quality gates to populate a shortlist.

6. Report
   - Update docs/V3_1_1_RELEASE_REPORT.md with the final counts, evidence
     coverage, mode, and output freshness.
   - Keep the release status as FULL_REFRESH_PARTIAL unless the reference and
     rent phases are later completed by a real network collection.
   - Do not commit/push generated databases or oversized output CSVs; commit
     only the report/code change if the operator asks.

Stop immediately and report if the databases are absent, tests fail, the
rescore attempts network access, or any action would bypass portal access
restrictions.
```
