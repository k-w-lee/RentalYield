# RentalYield v3.1.3 — Targeted Collection Readiness Patch and Fresh Collection Report

Date: 2026-12-17 (Asia/Kuala_Lumpur)
Base reviewed commit: `c7f45a4b78a7cd8862c67cfc09b39aa08aec31c6`
Release status: **`FULL_REFRESH_PARTIAL`** (must not be upgraded to
`FULL_REFRESH_COMPLETED` by a targeted segment collection).

## 1. Bottom line

The targeted reference-gap defect, executable targeted collection path and
completion-state repairs are implemented and tested. All 20 originally planned
canonical segments were attempted in two bounded batches using the approved
shared portal access. This produced real dedicated unrestricted reference
observations, fresh compatible rental observations and matched detail evidence,
and moved 64 advertised properties to `investment_data_eligible=yes`.

No project reached `QUALIFIED_WEALTH_BUILDING`; six project segments are
`DATA_QUALIFIED_UNATTRACTIVE` and the qualified shortlist remains empty. That is
an evidence outcome, not a relaxation opportunity: the existing qualification
thresholds were not changed. `FULL_REFRESH_PARTIAL` remains correct because the
complete intended market scope and all collection phases did not finish.
The deterministic targeted evidence can progress through qualification; a
profitable investment is not required for this collection test to succeed.

## 2. Targeted code changes

### 2.1 Research queue: separate unrestricted reference coverage

`backend/research_queue.py` now distinguishes at the row and plan level:

- ordinary `Supported Reference Count` (may be acquisition-budget-filtered);
- `Dedicated Unrestricted Reference Count`;
- `Transaction Reference Count`;
- `Unrestricted Reference Count` (dedicated unrestricted or actual transaction);
- `Unrestricted Reference Gap` and a planning `reference_gap` based only on
  unrestricted/transaction evidence.

An acquisition-budget-filtered reference population can no longer make the
planner allocate zero dedicated-reference requests. The allocator now reserves
2 rental and 2 dedicated-reference requests before the detail allocation (5
when the detail gap requires it), under the 9-request-per-segment cap in
`backend/config.yaml`. The regenerated plan has the required
`2 rental + 2 reference + 5 detail = 9` shape for the top five segments.

The planner now reports the production-like state correctly: before collection
the production reference audit had 0 supported rows with unrestricted reference
coverage, 0 dedicated reference observations in the separate reference table
and 0 transaction references.

### 2.2 Executable targeted collection CLI

New CLI in `backend/scraper.py` (documented in `backend/COMMANDS.txt` and the
README before use):

```bash
python backend/scraper.py \
  --execute-targeted-plan output/targeted_collection_plan.csv \
  --request-budget N [--targeted-plan-limit N]
```

The implementation lives in `backend/targeted_collection.py`. It:

- consumes the canonical `Canonical Project ID` and `Segment Key` from the plan
  and requires the target to exist after identity reconciliation;
- runs only the plan targets: no Phase A global district discovery, no full
  acquisition scrape and no global rent refresh;
- reuses the existing valid fresh sale snapshot;
- runs bounded whole-unit monthly rental search for the target project;
- runs a separate unrestricted asking-price reference search (`purpose=market_reference`,
  no `minPrice`/`maxPrice`) in the target's own portal area/district only;
- fetches mandatory detail evidence for independent sale units only after
  rental and reference collection, and skips detail work when the target
  segment still lacks compatible rental coverage;
- reuses rental search work per canonical project and reference search work per
  area within a run, so duplicate aliases/segment rows do not duplicate
  network collection;
- routes every HTTP call through the existing run-scoped `BudgetedScraper` and
  the shared `PortalAccessBreaker`; retries and extra pages count against the
  hard request budget;
- uses the existing parser, source payload hash, observed-at timestamps,
  deduplication and qualification gates; no synthetic provenance is created;
- stops immediately on a blocking portal response and preserves checkpoints;
- disables paid AI explicitly for the run (`verification.ai.enabled=false`).

The canonical identity that is used to choose collection targets and to store
rentals now comes from `identity_reconciled_sale_rows()`: authoritative portal
`listing_region` geography plus the audited one-to-one source-ID aliases. The
same reconciliation is applied to the separately stored reference rows before
they enter the reference population. Mallformed/legacy reference-table schemas
are migrated before the first targeted write (see section 5).

### 2.3 Collection generation completion state

`collection_generation_outcome()` and
`record_collection_generation_outcome()` now classify a generation from its
actual planned target scope and per-area `scrape_state` outcomes:
`COMPLETE`, `PARTIAL`, `CAPPED`, `FAILED`, `BUDGET_EXHAUSTED`,
`ACCESS_RESTRICTED`. A generation is marked `completed=1` only when every
expected target has a terminal successful coverage row for that generation.
Access restriction and budget exhaustion can never be recorded as complete.
The sale phase no longer relies on `not candidates` (the processed list was
never emptied) and the reference phase no longer ignores budget exhaustion.

### 2.4 Identity and geographic reconciliation before collection

- `scraper.collect_unique_projects()` now reconciles authoritative geography
  and audited source-ID aliases before grouping, so one real project cannot be
  searched twice under legacy and source-ID names.
- `_project_rent_segment_shortage()` uses the same reconciled rows and no
  longer sloppily ORs on a project display name across states.
- The sale parser passes `listing_region` into project identity, so a wrong
  search-scope state cannot override the portal's verified geography.
- The separate reference rows are reconciled with the same sale-row alias map
  and conservatively re-resolved for reference-only groups.
- Production verification: Sunway Geo Residence resolves all 19 rows to
  `selangor::sunway-geo-residence` (8 source-ID rows had search-scope
  `Kuala_Lumpur` but portal geography `Selangor`); TRX Residences resolves all
  23 rows to `kuala-lumpur::trx-residences`; there are zero rent associations or
  searches under `source::6134` or `source::18014`. Same-name projects in
  different states remain distinct, and the one ambiguous source group
  (`source::15504`, 24 rows, two project names) remains unresolved. The
  identity audit remains 363 applied groups + 1 skipped ambiguous group.

### 2.5 Legacy reference-table schema migration found during the live test

The first live targeted attempt (`2026-12-17 10:54`) found that production's
old `sale_reference_listings` table lacked the six price-correction columns the
shared listing upsert now expects. It made 2 HTTP requests (1 rental search;
1 reference search), stored **40 fresh Bangsar Hill Park rental observations**,
then aborted while persisting the first reference page. It did not lose the
rental work or any existing data.

`create_state_schema()` now migrates both `sale_listings` and
`sale_reference_listings` with the same shared column migration, and a
regression test covers the legacy reference table. The retry completed
normally. The 2 requests from this aborted attempt are included in the reported
request totals and the 45-request initial allocation.

## 3. Tests (mandatory before collection)

```bash
.venv/bin/python -m compileall -q backend
.venv/bin/python -m unittest discover -s backend/tests -v
```

Result: **298 tests, OK** (283-test baseline preserved + 15 new v3.1.3 tests),
exit code 0.

New tests in `backend/tests/test_v313_targeted_collection.py` cover:

1. budget-filtered acquisition references do not close the dedicated
   unrestricted reference gap (and dedicated/transaction evidence does close it);
2. production-like zero-dedicated fixture now plans nonzero reference requests
   (9-request shape: 2 rental, 2 reference, 5 detail);
3. targeted execution processes only the selected canonical project/segment
   (no other project, no other target segment);
4. the hard total HTTP budget includes retries and additional pages;
5. no global district discovery or full acquisition scrape runs;
6. identity/geography reconciliation happens before rental collection,
   including Sunway-like source-ID/legacy rows, wrong search-scope state,
   unrelated same-name state projects and unresolved ambiguous source IDs;
7. successful acquisition collection is classified `COMPLETE` and marked
   complete;
8. budget-exhausted reference collection remains incomplete
   (`BUDGET_EXHAUSTED`), with `CAPPED`/`FAILED`/`PARTIAL`/`ACCESS_RESTRICTED`
   distinguished separately;
9. HTTP 403 denial stops all subsequent targeted portal collection; an
   already-tripped shared breaker makes zero requests;
10. existing valid sale/reference/rent data survives a failed/interrupted
    collection (row counts and associations unchanged);
11. fresh rental evidence triggers full downstream financial recalculation
    (`monthly_rent`, gross/net yield, cash flow, annual rent);
12. diagnostic queue/plan outputs remain separate from qualified investment
    output fields and exclude qualified rows;
13. targeted refresh reports `TARGETED_SEGMENT_ONLY` and is not a
    full-market historical observation.

A mocked positive end-to-end targeted collection test runs the real CLI path
(production parsers, persistence, qualification, CSVs, workbook path, history
database, metadata) with a synthetic 6-unit target, 3 reference projects, 5
rental ads and 5 detail pages: it verifies rental/reference/detail ingestion,
canonical associations, qualification (5 units qualify), exports, zero global
discovery and a non-qualifying `calculation_run` history record. The legacy
reference-table migration has its own regression test.

## 4. Backup and access gate before live collection

Before any live request, SQLite-consistent backups were made with the SQLite
backup API (not file copies) and both source and backup passed
`PRAGMA integrity_check`:

- `scrape_state.v313-backup-20261217T025320Z.db`
- `rent_cache.v313-backup-20261217T025320Z.db`
- `market_history.v313-backup-20261217T025320Z.db`

`output/v313_db_backups.json` records paths, sizes and SHA-256 hashes; the
source databases also passed integrity checks after collection. Existing data
was not discarded: final `sale_listings` count is **30,029** (unchanged) and
the rent observation table retains the legacy rows. The backup preserves the
pre-collection state (12,944 legacy rent rows). 454 new rent listing rows were
inserted and 113 legacy listing rows were re-observed in place with genuine
fresh provenance (new parser/hash/observed_at and `evidence_status=current`), so
12,831 legacy-unverified rows remain; none of the remaining 12,831 can qualify
because legacy rows still fail the provenance gate. The old values of the 113
re-observed rows are preserved in the verified backup.

The shared portal breaker is unchanged (3 consecutive 403 threshold, shared by
all clients). Live requests were permitted: no 403/CAPTCHA/auth response
occurred; the final portal snapshot is `status=OK`, `tripped=false`. No
request was made after any access restriction. Paid-AI calls: **0** (explicitly
disabled; no AI client was reachable in targeted mode).

## 5. Live targeted collection — request accounting

Two batches were run from the canonical plans
(`output/targeted_collection_plan.csv` for top five, then
`output/targeted_collection_plan_batch2.csv` for the remaining original 15
segments, with allocations refreshed from post-batch evidence).

| Batch | Targets | Rental req | Reference req | Detail req | Total |
|---|---:|---:|---:|---:|---:|
| Initial top five (failed pre-fix attempt) | 1 attempted | 1 | 1 | 0 | 2 |
| Initial top five retry (top 5) | 5 | 7 | 10 | 25 | 42 |
| Remaining 15 | 15 | 24 | 18 | 65 | 107 |
| **Aggregate** | **20** | **32** | **29** | **90** | **151** |

- Initial allocation: **44 of 45** requests used (2 failed attempt + 42 retry).
- Remaining allocation: **107 of 136** requests used.
- Aggregate cap: **151 of 180** requests used, **29 remaining**; the hard budget
  was never exceeded, and no target was started without full planned budget.
- All 151 requests received HTTP responses; the two aborted-attempt requests
  both received a response. Retries and extra pages were counted through the
  same `RequestBudget`.
- All 20 original planned targets were attempted. Duplicate canonical/area work
  was reused: e.g. the second Symphony Heights segment reused its project rental
  search, and reference searches were reused for same-area targets in the same
  run. This is why actual requests are below the static plan totals.
- Per-target actuals, phase outcomes, stored/usable observations and remaining
  gaps are in `output/targeted_collection_execution.json` and `.csv`; the
  preserved top-five summary is `output/v313_batch1_execution.json`/`.csv`.
- The first batch met the success criteria before continuation: fresh supported
  rentals were stored, dedicated unrestricted references were stored, canonical
  rental associations were correct, detail evidence matched, financials were
  recalculated only from evidence, and 18 properties progressed to
  `investment_data_eligible` before the second batch. Both batches retained
  `FULL_REFRESH_PARTIAL` and `evidence_coverage=TARGETED_SEGMENT_ONLY`;
  `qualifying_history_observation=false`.

## 6. Final deterministic state

| Measure | After targeted collection |
|---|---:|
| Sale observations retained | **30,029** (unchanged; no new sale acquisition) |
| Fresh data-integrity-valid sale observations / units | **4,305 / 4,255** |
| Fresh (0–7d) sale raw observations reused | **4,591** |
| Total rent observations | **13,398** |
| New rent listing rows added | **454** |
| Legacy rent rows re-observed with fresh provenance | **113** |
| Current-provenance rent observations | **567** |
| Fresh supported rental observations | **401** |
| Legacy-unverified rent observations still excluded | **12,831** |
| Dedicated unrestricted reference observations stored | **430** (69 projects) |
| Subjects supported with unrestricted reference coverage | **6,231** |
| Transaction reference observations | **0** |
| Fully matched fresh detail observations / units | **97 / 97** (from 18 before) |
| Rent-estimate-eligible properties | **752** |
| Financially scored properties (gross yield populated) | **752** |
| Investment-data-eligible properties | **64** |
| Project-rank-eligible properties | **64** |
| Qualified shortlist properties | **0** |
| Qualified project segments (`QUALIFIED_WEALTH_BUILDING`) | **0** |
| Unattractive project segments (`DATA_QUALIFIED_UNATTRACTIVE`) | **6** |
| Qualified projects exported | **0** |

The six `DATA_QUALIFIED_UNATTRACTIVE` segments are M City 1BR 750–1000 sqft,
Serviced Residence @ Razak City Residences (RC Residences) 2BR 750–1000,
The Leafz @ Dedaun 2BR 1000–1300, Arte Plus 2BR 750–1000, Suite Enesta 3BR
1300–1600, and Pantai Hillpark 5 3BR 1000–1300. They pass the data/evidence
qualification gates but fail the existing wealth-creation attractiveness
tests; they are kept separate from qualified projects.

Other final evidence-state counts: `data_integrity_valid=4,305`;
`opportunity_eligible=29,576`; `price_reference_eligible=4,254`;
`rent_estimate_eligible=752`; `material_review_required=1,455`.
Reference verdicts across 30,029 sale rows: SUPPORTED 14,724, INSUFFICIENT
14,535, INDICATIVE 325, CONTRADICTORY 445. Of the supported rows, 6,231 have
dedicated/unrestricted reference coverage and 8,493 remain acquisition-only.

### Financial identity validation

Across the 752 scored rows: 0 gross-yield mismatches
(`gross_yield_pct == annual_rent / price * 100`), 0 annual-rent identity
mismatches (`annual_rent == monthly_rent * 12`), and 0 wealth-creation identity
mismatches (`cumulative_wealth_creation_5y == average_monthly_wealth_creation_5y * 60`).
Re-running the production financial invariant check returned no failure
reasons for any scored row.

### Remaining gaps and exclusions

- Research queue still contains 4,308 non-qualified canonical segments. Gaps:
  **4,266** lack the minimum compatible rental coverage, **4,307** lack
  mandatory matched detail coverage, and **3,972** retain an unrestricted
  reference gap. The next top-20 plan asks for **125** requests
  (**40 dedicated reference + 85 detail; 0 rental**) and remains unexecuted.
  After the batch, every current top-20 segment has adequate compatible rental
  coverage; the remaining binding gaps are dedicated reference coverage and
  mandatory detail evidence.
- Top remaining exclusion reasons (overlapping, counted per applicable reason
  over 30,036 audit rows): search-card-only evidence 29,895; detail not checked
  29,588; rent estimate not qualified 29,277; compatible/independent rent sample
  insufficient (both 29,277); financial fields missing 29,269; rent observation
  stale 29,188; sale/rent observation gap 29,188; transaction type unresolved
  25,438; area unit unresolved 25,430; sale observation stale 25,428; price
  reference insufficient 14,535; material review required 1,455; missing/invalid
  bedrooms 1,052; credibility not eligible / verification rejected 453;
  contradictory reference 445; indicative reference 325; inactive listing 285;
  auction confirmed 95; invalid semantic price 46.
- Unscored rows: 29,042 no compatible rent estimate, 222 marketing-title project
  names, 8 missing price/area, 5 unsupported sale price semantics, 4 broad
  sanity price, 2 non-whole-unit semantics, 1 missing area.
- The full-market coverage remains `PARTIAL`: only 65/154 state-qualified areas
  have sale data, 25,438/30,029 sale observations are older than 30 days, and
  large parts of the planned reference/detail work remain uncollected. These
  are why the release status must stay `FULL_REFRESH_PARTIAL`.

## 7. Artifacts

- `output/targeted_collection_plan.csv` — regenerated canonical plan after final
  rescore (20 rows, 125 remaining requests).
- `output/targeted_collection_execution.json` / `.csv` — final batch execution
  record, per-target phase requests/responses, usable observations and gaps.
- `output/v313_batch1_execution.json` / `.csv` — preserved top-five batch record.
- `output/run_metadata.json` — final release status, evidence coverage,
  freshness, qualification states, reference-source summary and targeted
  execution summary.
- `output/project_research_queue.csv`, `output/reference_source_population_audit.csv`,
  `output/project_identity_alias_audit.csv`, `output/data_integrity_audit.csv`.
- `output/v313_db_backups.json` — hashes of the pre-collection SQLite backups.

Release status remains **FULL_REFRESH_PARTIAL**. No paid-AI call was made. No
full-market completion is claimed.
