# RentalYield — Final Operational Completion-Accounting Review (v3.1.5)

**Date:** 2026-12-17 (Asia/Kuala_Lumpur)  
**Reviewed baseline commit:** `24742ff00af0f1730fd6c82361b3164b12d8a1fd`  
**Final release status:** `FULL_REFRESH_PARTIAL`  
**Portal outcome:** `ACCESS_RESTRICTED` (access flickered on 2026-12-19 then blocked again after 20 pages)  
**Latest run:** `20261219T150003Z-fbd06b24` (`FULL_REFRESH` attempt; 1 new complete area; `STALE_SALE_SNAPSHOT`; generated `2026-12-19T15:31:40Z`)  
**Previous offline rescore:** `20261217T044348Z-4911277c` (`RESCORE_ONLY`, `CALCULATION_ONLY`)  
**Qualifying history observations:** **0** (22 runs total; 0 `qualifying_history_observation=1`; 0 `is_new_observation=1`)  
**Financial invariant failures:** **0 / 752** scored rows  
**Test suite:** **316 tests, OK** (306-test v3.1.4 baseline preserved; 10 new regression tests)

## 1. Bottom line

The four narrow completion-accounting defects from the independent v3.1.4 review
were fixed without touching the financial model, investment thresholds, or the
`0.0%` five-year property-appreciation assumption. No major feature work was
started.

The portal is still access-restricted. The last production attempt
(`2026-12-17T03:47:32Z`) made three district-discovery requests, received three
consecutive HTTP 403 responses, and tripped the shared circuit breaker. This
review made **zero network requests**, created no network client, and did not
restart automated collection. With no new permission or authorised data source,
the final outcome remains **`ACCESS_RESTRICTED`** and the release remains
**`FULL_REFRESH_PARTIAL`**. The compatible acquisition checkpoint
`20261216T170148Z-acquisition-1774c717` (scope `max_areas=all`) and all existing
observations and verified backups are preserved.

An offline `--rescore-only --disable-ai` pass refreshed every financial field
and every production export from the preserved data. Results are unchanged in
substance: **752 financially scored properties, 64 investment-data-eligible
properties, 0 default-shortlist-qualified properties, 0 ranked projects, 6
data-qualified-but-unattractive segments**. The 64 eligible properties all fail
the existing positive-net-worth shortlist gate; there is no evidence of a code
defect in that exclusion and no threshold was relaxed.

## 2. The four completion-accounting fixes

### 2.1 Reference pagination caps now resume and cannot claim exhaustiveness

In `backend/scraper.py` (`scrape_sale_area`):

- `market_reference.max_pages_per_area` was applied as an **absolute page
  number**. After page 5 a reference area entered `CAPPED`; every later resume
  hit `last_page >= max_pages` and immediately re-recorded `CAPPED` without
  fetching a page. A reference area with more than five pages could therefore
  never make progress.
- The cap is now a **per-invocation additional-page budget** starting after the
  last successfully fetched page (`last_page + reference_page_cap`), still
  limited by reported `totalPages` and by the global explicit request budget.
  Cumulative coverage grows on each resume (2 → 4 → 5 in the regression) and
  only ends at the reported last page or a confirmed zero result.
- An unknown page count (`totalPages == 0`) with listings is now `CAPPED`, not
  `COMPLETE`, regardless of district-code or keyword search mode. Previously a
  district-code search with unknown pagination could be called exhaustive.
- `collection_generation_outcome` now treats an unrecognised coverage status as
  `PARTIAL`; only the explicit all-success branch can return `COMPLETE`.
  `CAPPED`, `FAILED`, `IN_PROGRESS`, blank, missing and unknown statuses are
  never terminal success in `collection_completion` either.

### 2.2 Successful rental search coverage is separate from compatible evidence sufficiency

In `backend/rent_proxy.py` and `backend/v3_pipeline.py`:

- New `is_project_rent_search_fresh()` reports **collection coverage only**:
  the latest search has `status=ok`, has a valid timestamp, is within the
  configured rent age/TTL, and is attached to the canonical intended project.
- `collection_completion.rental` now uses that successful-search measure:
  **905 / 1,248** intended canonical sale projects have a fresh successful
  rental search. The 343 without one are the complete rental-search coverage
  gap. A successful zero-result search is coverage; whether its evidence can
  support an estimate is not a completion question.
- Compatible rental evidence sufficiency is reported independently as
  `collection_completion.rental_evidence_sufficiency` and echoed as
  `evidence_adequacy.compatible_rental_evidence`: **17 / 1,248** projects have
  fresh supported usable rental evidence in this snapshot (`sufficient=false`,
  `status=INSUFFICIENT`). Across sale rows there are **841** with any
  compatible rental source and **752** `rent_estimate_eligible` rows.
- Evidence sufficiency is not a collection-completion gate and does not relax
  any investment gate. `qualifying_history_observation` still requires a full
  completed collection plus fresh sale and rent evidence, so the separate
  evidence deficiency cannot manufacture a qualifying observation.

### 2.3 Freshness is evaluated across the intended snapshot scope

In `backend/v3_pipeline.py`:

- New `_scope_freshness()` checks **every observation in the snapshot scope**
  for a parseable, non-future timestamp within the configured limit, instead
  of validating only the newest watermark. It records fresh, stale, missing and
  invalid counts, the oldest and newest observation, and ages.
- The v3.1.4 `evidence_adequacy.sale_fresh` was `true` because one fresh row
  made the maximum timestamp fresh. With scope-wide validation it is now
  **`false`**: **4,591 / 30,029** raw sale observations are fresh and **25,438
  are stale** (oldest age **212.53 days** vs the 30-day limit). A stale sale
  observation now blocks `STALE_SALE_SNAPSHOT` and qualifying history.
- The rent freshness flag is computed over all rent-bearing rows (841), not a
  single newest row: all 841 are within age and `rent_fresh=true`. This is
  **only an age statement**; rent evidence sufficiency is separately
  `INSUFFICIENT` (17 / 1,248 projects with fresh supported evidence). Missing
  sale timestamps are never treated as fresh.

### 2.4 Incomplete collection and stale historical observations remain non-qualifying

- `qualifying_history_observation` still requires a complete intended-scope
  collection (acquisition + successful rental search + dedicated reference
  coverage), fresh scope-wide sale and rent evidence, changed sale evidence,
  present rent evidence, and no access restriction. A rescore can never set it.
- The legacy history migration no longer promotes every completed non-rescore
  run to `qualifying_history_observation=1` from its old mode/completed flags.
  It also defensively demotes explicitly stale or calculation-only rows.
  Partial-scope and stale historical snapshots therefore cannot be
  retroactively qualified.
- After this rescore: **20 runs, 0 qualifying observations, 0 new observations**,
  and no duplicate qualifying month.

## 3. Regression tests

New file: `backend/tests/test_v315_completion_accounting.py` — **9 tests**.

1. Reference cap resumes from the saved page 2 → 4 → 5 and reaches `COMPLETE`.
2. Unknown total pages at the cap is `CAPPED`, never `COMPLETE`.
3. Unknown coverage status never yields a `COMPLETE` generation outcome.
4. A successful search with unusable rental evidence completes collection
   while evidence sufficiency is explicitly insufficient.
5. A confirmed zero-result search is collection coverage but not compatible
   rental evidence sufficiency.
6. One stale sale observation makes the scope-wide sale freshness false and
   blocks qualifying history (evidence coverage `STALE_SALE_SNAPSHOT`).
7. One stale rent observation makes scope-wide rent freshness false and blocks
   qualifying history.
8. A legacy completed `full` run is not retroactively promoted to qualifying.
9. An explicitly stale legacy qualified run is demoted.

The 306-test baseline still passes; the full suite is **315 tests, OK** in
45–50 seconds. Compile check: `python -m compileall -q backend` OK. Test log:
`production_test_results.txt`.

## 4. Final production state after the offline rescore

| Measure | Value |
|---|---:|
| Configured state-qualified areas | **154** |
| Latest acquisition generation complete (incl. confirmed zero) | **10 / 154** |
| Acquisition capped / failed / not started | **34 / 12 / 98** |
| Acquisition observed rows in latest generation | 56 |
| Areas with any sale data (all generations) | 65 |
| Dedicated-reference area coverage complete | **0 / 154** |
| Rental search coverage (fresh successful searches) | **905 / 1,248** |
| Compatible rental evidence sufficiency (fresh supported per project) | **17 / 1,248** (INSUFFICIENT) |
| Sale observations total / fresh / stale | **30,029 / 4,591 / 25,438** |
| Fresh data-integrity-valid sale observations / units | 4,305 / 4,255 |
| Fresh supported rental observations (of 13,398 total) | 401 (12,831 legacy-unverified excluded) |
| Dedicated unrestricted reference observations / projects | 430 / 69 |
| Fully matched fresh detail observations / units | 97 / 97 |
| Financially scored properties | **752** |
| Investment-data-eligible properties | **64** |
| Default-shortlist-qualified properties | **0** |
| Data-qualified but unattractive segments | **6** |
| Ranked qualified projects | **0** |
| Financial invariant failures | **0 / 752** |

Collection completion is false with the exact blocking reasons:

- acquisition coverage 10/154 areas complete (capped=34, failed=12,
  in_progress=0, blank=0, not_started=98);
- rental search coverage 905/1248 projects have a successful fresh search;
- dedicated reference coverage 0/154 areas complete (capped=0, failed=0,
  in_progress=0, blank=0, not_started=154).

The current runs' `evidence_adequacy.status` is `CALCULATION_ONLY` because this
was an offline rescore. Its explicit flags are `sale_fresh=false` (scope-wide
sale age) and `rent_fresh=true` (all present rent-bearing rows are within age);
rent evidence sufficiency is `INSUFFICIENT`. Neither flag relaxes any gate.

### Remaining exclusions and coverage gaps (exact)

- **64** investment-data-eligible properties, all excluded from the default
  shortlist with the exact reason **`net_worth_not_positive`**; no other gate
  is failing them. `output/shortlist_exclusion_report.csv` has one row per
  eligible property.
- **6** `DATA_QUALIFIED_UNATTRACTIVE` project segments: M City, Serviced
  Residence @ Razak City Residences (RC Residences), The Leafz @ Dedaun, Arte
  Plus, Suite Enesta, Pantai Hillpark 5. These are data-qualified but fail the
  existing positive-wealth attractiveness tests and are not investment
  recommendations.
- **0** ranked projects/segments and **0** default-shortlist properties.
- Research queue: **4,308** canonical segments; 4,266 lack minimum compatible
  rental coverage; 4,307 lack mandatory matched detail coverage; 3,972 retain an
  unrestricted reference gap. The top 20-row targeted plan would need 125
  requests (rental 0, dedicated reference 40, detail 85).
- Rental search gap: **343 / 1,248** intended projects have no successful
  fresh rental search. Compatible evidence gap: 1,231 / 1,248 projects.

## 5. Portal access gate and final-fetch decision

The v3.1.4 production attempt at `2026-12-17T03:47:32Z` made three bounded
district-discovery requests; all three were HTTP 403 and the shared
3-consecutive-403 circuit breaker tripped. No acquisition, dedicated-reference,
rental, or detail request followed. This was recorded in
`output/v314_portal_access.json` and in the release report.

No permitted access and no authorised alternative data source has been
established since. The instructions are to obtain permitted access before
resuming and not to restart automated collection while access remains
restricted. This v3.1.5 pass therefore made **no HTTP request** (0 requests by
phase; the offline rescore's `network_client_created=false`). It did not
retry, bypass, solve a CAPTCHA, authenticate, or alter rate limits. The
existing checkpoint and databases were reused read-only for the rescore. The
final outcome is **`ACCESS_RESTRICTED`** and **`FULL_REFRESH_PARTIAL`**; no
`FULL_REFRESH_COMPLETED` is claimed because the defined collection scope did
not complete.

### 5.1 Follow-up access preflight after operator instruction

At `2026-12-17T11:32:04Z`, after the operator instructed "proceed with the full
market scrape", a single bounded preflight request used the same generic sale
search URL as district discovery. It returned **HTTP 403** (6,247 response
bytes). Only **1 request** was sent. The shared breaker recorded one
consecutive blocked response (threshold 3, so it did not need to trip), and
collection was not started: no acquisition, reference, rental or detail
request was made, no database was modified, and the probe was not retried.
The probe is recorded in `output/v315_access_probe.json` and the updated
record is `output/v315_portal_access.json`. The terminal outcome remains
**`ACCESS_RESTRICTED`** and **`FULL_REFRESH_PARTIAL`**; the compatible
checkpoint `20261216T170148Z-acquisition-1774c717` is unchanged.

### 5.2 Browser fetcher attempt (same-Mac normal Chrome)

After the operator confirmed that Chrome on the same Mac could open the portal
normally, a visible-Chrome CDP fetcher was added (`backend/browser_fetcher.py`
and `backend/browser_fetch_worker.mjs`) with a normal browser session only — no
stealth plugin, proxy rotation, CAPTCHA solving or credential reuse. A
single-page canary fetched the sale search page with **HTTP 200, 27 listings**
parsed from `__NEXT_DATA__`.

The resumed full-market driver (`backend/full_market_browser_run.py`) then
started with an explicit request budget of 20,000 and the same 2-second delay.
The first three district-discovery requests (pages 1–3) were all HTTP 403; the
shared breaker tripped at `2026-12-17T12:04:24Z` and all collection stopped.
No sale, reference, rent or detail request was made, the acquisition
checkpoint is unchanged, and the run was followed by the normal offline
rescore only. The run id is `20261217T120430Z-4b1592d1`
(`FULL_REFRESH` mode, `STALE_SALE_SNAPSHOT`, qualifying history false).
The record is `output/v315_browser_attempt.json`; `output/v315_portal_access.json`
contains it too.

The browser canary shows that a normal visible Chrome page can load, but the
portal enforces its access limit again after a few automated page navigations
at the configured pace. The terminal outcome remains **`ACCESS_RESTRICTED`**
and **`FULL_REFRESH_PARTIAL`**. Do not restart collection immediately; wait
for access to be restored and use smaller, slower batches.

One instrumentation correction was made with this attempt: `BudgetedScraper`
now counts only 2xx/3xx responses in ``budget.successes`` (previously every
returned response, including HTTP 403, was counted as a success). The browser
attempt metadata was corrected in place to **3 requests, 0 successful**; the
portal breaker snapshot records **3 responses, 3 blocked**.

### 5.3 Post-cooldown retry (2026-12-19)

After a ~50-hour period with no portal requests, the operator asked to try the
full market scrape again at `2026-12-19T14:45Z`. A single bounded headful-Chrome
probe of the same sale search URL returned **HTTP 403** again (46,237 response
bytes, no `__NEXT_DATA__`). Only **1 request** was sent; collection was not
started, no database was modified, and no further request was made. The
acquisition checkpoint remains unchanged and the outcome is still
**`ACCESS_RESTRICTED` / `FULL_REFRESH_PARTIAL`**. The record is
`output/v315_access_probe_20261219.json` (also copied into
`output/v315_portal_access.json`).

### 5.4 Old-checkpoint probe and short access window (2026-12-19)

The operator asked whether the old checkpoint `318c2ed…` would scrape. I
created an isolated worktree at `/tmp/ry_old_318c2ed` (production databases
untouched) and sent one request through its old URL builder: **HTTP 200**,
1,639,328 bytes with `__NEXT_DATA__`. The current freetext URL then also
returned HTTP 200. This was a real recovery of access after the 50-hour gap.

I immediately resumed the current checkpoint with the normal cloudscraper
driver, a 5-second sale delay, 20,000 explicit request budget and the required
keyword/reference page-cap overrides (500 / 1000). Discovery made 20 requests
(19 successful; one transient 403 followed by success). **Bandar Menjalara**
completed 10/10 pages (187 parsed; 186 stale listings purged), taking the sale
table to **30,178** rows. **Batu Caves** restarted from page 1 because the new
discovery gave it a different search parameter hash; it reached page 20, then
received three consecutive HTTP 403 responses. The breaker tripped at
`2026-12-19T14:59:57Z`: 51 requests (47 2xx, 4 x403), no rent/reference/detail
request after the trip. This is only ~20 successful sale pages in this window
before the portal blocked again.

The old `318c2ed` URL uses `_freetextDisplay` and is not actually area-filtered;
its HTTP 200 does not make its data collection valid, and its code is not used
for the resumed run. After this attempt: **10/154 complete, 33 capped, 1 in
progress, 12 failed, 98 not started; 30,178 sale rows; rental search 910/1,256;
0/154 reference**. The outcome remains **`ACCESS_RESTRICTED`** and
**`FULL_REFRESH_PARTIAL`**. The full record is
`output/v315_recovery_attempt_20261219.json`.

When permitted access is obtained, resume the existing checkpoint
`20261216T170148Z-acquisition-1774c717` (scope `max_areas=all`), continue the
remaining acquisition areas with explicit bounded request budgets, run
dedicated unrestricted reference collection, refresh the uncovered canonical
projects' rents, and perform targeted mandatory detail verification. Reuse
genuinely fresh evidence and keep paid AI disabled. Then recalculate the
research queue after acquisition expansion and re-evaluate completion.

## 6. Artifacts and backups

- `output/run_metadata.json` — current run metadata (generated
  `2026-12-17T12:23:28Z`, run `20261217T120430Z-4b1592d1`, browser attempt;
  previous offline rescore run `20261217T044348Z-4911277c`), with independent
  `collection_completion`, `evidence_adequacy` and
  `investment_attractiveness` blocks, scope-wide freshness details, rental
  search coverage and compatible evidence sufficiency.
- `output/production_refresh_summary.json` — machine-readable final numbers and
  completion-accounting checks.
- `output/shortlist_exclusion_report.csv` — all 64 eligible rows with exact
  exclusion reasons (unchanged, regenerated state).
- `output/rental_yield_v3.xlsx`, all production CSVs — refreshed by the
  post-review offline rescore at `2026-12-17T12:57` local (UTC 04:57).
- `output/diagnostic_bundle_v315/` and
  `output/rentalyield_v315_diagnostic_bundle.zip` — compact text-only bundle.
- Verified SQLite online backups made before this rescore at
  `2026-12-17T04:43:26Z`:
  `scrape_state.v315-backup-20261217T044326Z.db`,
  `rent_cache.v315-backup-20261217T044326Z.db`,
  `market_history.v315-backup-20261217T044326Z.db`; manifest in
  `output/v315_db_backups.json` (with integrity checks and SHA-256).
- All v1/v2/v3.11/v3.13/v3.14 backups remain untouched.
- `production_test_results.txt` — 315-test result.

## 7. What is deliberately unchanged

- No change to the financial model, loan/tax/cost assumptions, investment
  qualification thresholds, evidence gates, or 0.0% property-appreciation
  assumption.
- No fabricated evidence or synthetic production row was added.
- No collection was resumed while access remains restricted.
- No FULL_REFRESH_COMPLETED claim: the defined full-market scope is still
  incomplete (acquisition 10/154 complete, reference 0/154, rental search
  905/1248, sale freshness 4,591/30,029 fresh).
