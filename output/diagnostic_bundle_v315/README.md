# RentalYield v3.1.5 diagnostic bundle

Generated: 2026-12-17T04:57:40Z
Run: 20261217T044348Z-4911277c (offline qualification rescore)
Release status: **FULL_REFRESH_PARTIAL**
Portal outcome: **ACCESS_RESTRICTED** (no new network request)

This is a compact, text-only handoff for reviewing the final production
qualification state. It is not an investment recommendation. The last
production attempt on 2026-12-17 was stopped by the shared portal circuit
breaker after 3 consecutive HTTP 403 responses during district discovery.
No acquisition, reference, rental or detail request followed that restriction.
The v3.1.5 review made zero network requests. A later single-request access
preflight on 2026-12-17T11:32:04Z also returned HTTP 403. A normal headful
Chrome fetcher then loaded one sale page successfully (HTTP 200, 27 listings),
but the resumed discovery requests were HTTP 403 and the shared breaker stopped
collection. No acquisition data changed; the acquisition checkpoint remains
intact.

## Contents

| File | Purpose |
|---|---|
| `qualification_counts.json` | Machine-readable answer to the required qualification counts |
| `METRICS.json` | Full metric summary incl. scope-wide freshness, gaps, exclusions and invariants |
| `run_metadata.json` | Current post-rescore run metadata |
| `shortlist_exclusion_report.csv` | All 64 investment-data-eligible rows and their exact shortlist exclusion reasons |
| `representative_scored_properties.csv` | Representative scored rows incl. all investment-data-eligible properties |
| `project_summaries.csv` | All 1,434 project summaries (selected columns) |
| `unattractive_project_segments.csv` | The six DATA_QUALIFIED_UNATTRACTIVE segments |
| `portal_access.json` | Access-restriction record, request counts and no-retry statement |
| `db_backups.json` | Pre-rescore SQLite backup paths, hashes and integrity results |
| `production_test_results.txt` | compileall OK and 315-test suite result |
| `production_refresh_report.md` | Full v3.1.5 completion-accounting report |
| `MANIFEST.json` | File sizes and SHA-256 hashes |

## Headline result

- 154 configured areas; latest acquisition generation covers 56 (10 complete, 34 capped, 12 failed, 98 not started).
- 0/154 dedicated reference areas complete.
- Rental search coverage: 905/1,248 intended projects have a fresh successful search; compatible rental evidence sufficiency is 17/1,248 and reported separately.
- Scope-wide sale freshness: 4,591 fresh of 30,029 sale observations; 25,438 stale -> `sale_fresh=false`. All 841 rent-bearing rows are within the age limit (`rent_fresh=true`), but compatible rental evidence is still INSUFFICIENT.
- 30,029 sale observations retained; 4,305 fresh data-integrity-valid; 401 fresh supported rentals; 430 dedicated unrestricted reference observations; 97 fully matched fresh detail observations.
- 752 financially scored; 64 investment-data-eligible; 0 default-shortlist-qualified; 0 qualified/ranked projects; 6 data-qualified-but-unattractive segments.
- All 64 eligible rows fail the existing positive-net-worth shortlist gate (net_worth_not_positive); median 5-year average monthly net-worth improvement is RM -1,006.26.
- 0 financial invariant failures across the 752 scored rows.
- 20 history runs; 0 qualifying history observations; 0 new observations; 0 duplicate qualifying months.

Raw full CSVs, databases, workbooks and zip archives are intentionally excluded from this text bundle.
