# RentalYield v3.1.4 diagnostic bundle

Generated: 2026-12-17T04:02:07Z
Run: 20261217T034819Z-b5f21dce (offline qualification rescore)
Release status: **FULL_REFRESH_PARTIAL**

This is a compact, text-only handoff for reviewing the production qualification state.
It is not an investment recommendation. The production refresh attempt on 2026-12-17
was stopped by the shared portal circuit breaker after 3 consecutive HTTP 403
responses during district discovery. No production acquisition, reference, rental or
detail request followed the restriction; the acquisition checkpoint remains intact.

## Contents

| File | Purpose |
|---|---|
| `qualification_counts.json` | Machine-readable answer to all required qualification counts |
| `METRICS.json` | Full metric summary incl. freshness, gaps, exclusions and invariants |
| `run_metadata.json` | Current post-rescore run metadata |
| `shortlist_exclusion_report.csv` | All 64 investment-data-eligible rows and their exact shortlist exclusion reasons |
| `representative_scored_properties.csv` | Representative scored rows incl. every investment-data-eligible property |
| `project_summaries.csv` | All 1,434 project summaries (selected columns) |
| `unattractive_project_segments.csv` | The six DATA_QUALIFIED_UNATTRACTIVE segments |
| `portal_access.json` | Access-restriction record and request counts by phase |
| `db_backups.json` | Pre-attempt SQLite backup paths, hashes and integrity results |
| `production_test_results.txt` | compileall OK and 306-test suite result |
| `production_refresh_report.md` | Full production refresh report |
| `MANIFEST.json` | File sizes and SHA-256 hashes |

## Headline result

- 154 configured areas; latest acquisition generation covers 56 (10 complete, 34 capped, 12 failed, 98 not started).
- 0/154 dedicated reference areas complete; 17/1,248 canonical sale projects have fresh supported rental coverage.
- 30,029 sale observations retained; 4,591 fresh raw / 4,305 fresh data-integrity-valid; 401 fresh supported rentals; 430 dedicated unrestricted references; 97 fully matched detail observations.
- 752 financially scored; 64 investment-data-eligible; 0 default-shortlist-qualified; 0 qualified/ranked projects; 6 data-qualified-but-unattractive segments.
- All 64 eligible rows fail the existing positive-net-worth shortlist gate (net_worth_not_positive); median 5-year average monthly net-worth improvement is RM -1,006. Their exclusion report is included.
- 0 financial invariant failures across the 752 scored rows.

Raw full CSVs, databases, workbooks and zip archives are intentionally excluded from this text bundle.