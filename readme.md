# Rental Yield — PropertyGuru Malaysia scraper and shortlist engine

A data-driven shortlisting tool for residential property investors in Kuala Lumpur and Selangor. It collects sale and rent listings from PropertyGuru Malaysia, estimates conservative rental income from comparable units, calculates cash flow, net yield, cash-on-cash return and stress-tested debt service, then ranks candidates so a human can verify the final few.

This is a **screening tool**, not a valuation or financial-advice tool. Asking rents and asking prices are not the same as signed tenancies and transacted values. Always verify a shortlisted unit against the actual SPA, maintenance statements, tenancy agreement and a site visit.

> **v3.1 data note (16 December 2026).** The checked-in sale snapshot is still from 18–19 May 2026 and only 47 of 154 state-qualified area entries are covered. The v3.1 offline rescore deliberately produced **0 scored listings, 0 default shortlist candidates, 0 project segments and 0 ranked projects**. The legacy rent cache (12,944 observations) was migrated for audit but its whole-unit/frequency semantics were never recorded, so it does not automatically qualify; the legacy sale snapshot also lacks transaction-type and measurement-unit provenance, and the cached detail evidence is 379 rows (44 active, 335 redirected/removed). The v3.1 output is therefore the correct conservative outcome for a stale, incomplete snapshot: **26,511** unresolved opportunity rows and **1,214** suspicious/rejected rows remain visible for investigation, and 1,362 project/segment candidates are shown unranked with deficiency reasons. History database: **no qualifying market-observation months** (the old “completed” snapshots were all rescore calculations). Run a full sale scrape and a fresh user-assisted rent cache before acting. See the remediation report: [docs/V3_1_REMEDIATION_REPORT.md](docs/V3_1_REMEDIATION_REPORT.md).

> **v3.1.1 data note (17 December 2026).** The strict offline gate passed (268 tests). The isolated pilot passed and produced 298 parsed sale rows, 72 verified detail pages, 25 investment-eligible units and 1 flagged individual candidate, but no wealth-ranked project segment. The full KL/Selangor refresh was attempted and stopped after the portal returned persistent HTTP 403 responses: 56 of 154 areas were attempted, 34 capped, 12 failed, and reference/rent phases did not run. The release status is **`FULL_REFRESH_PARTIAL`**; final ranking/export on the partial production data is deliberately pending the offline `--rescore-only` command. Do not treat the partial generation as a completed full refresh. See [docs/V3_1_1_RELEASE_REPORT.md](docs/V3_1_1_RELEASE_REPORT.md).


> **v3.1.5 final completion-accounting note (17 December 2026).** The last
> production attempt remains `ACCESS_RESTRICTED` (3 consecutive HTTP 403
> responses) and the release status remains `FULL_REFRESH_PARTIAL`. No network
> collection was restarted. Four narrow v3.1.4 accounting defects were fixed
> and 9 regressions added (315 tests, OK): resumable reference pagination,
> separate rental-search coverage vs compatible-evidence sufficiency,
> scope-wide freshness, and non-qualifying legacy/stale history. Final offline
> run `20261217T044348Z-4911277c`: 752 scored, 64 investment-data-eligible,
> 0 shortlist-qualified, 0 ranked projects, 0 financial invariant failures.
> See [docs/V3_1_5_COMPLETION_ACCOUNTING.md](docs/V3_1_5_COMPLETION_ACCOUNTING.md).

## Latest changes (December 2026)

### v3.1.1 upgrade — final review remediation

- Detail evidence is now field-level (`MATCHED`/`MISMATCHED`/`MISSING`/`NOT_APPLICABLE`) and requires positive evidence for listing ID, project/geographic identity, transaction type, whole-unit price semantics, currency, price, validated area/unit, bedroom/studio count and material layout. Missing attributes can no longer become `DETAIL_FIELDS_MATCHED`; missing `statusCode` is not active; detail area/bedrooms are read from the verified PropertyGuru metatable/amenities fields.
- Independent market-price qualification is explicit (`price_reference_status` SUPPORTED/INDICATIVE/INSUFFICIENT/CONTRADICTORY). Material low-price anomalies and suspicious clusters require independent observations near the subject price (or transaction evidence) plus identity-confirming detail evidence — a high benchmark alone proves only that the price is anomalous.
- Price parsing is word-boundary safe (`RM2,000/month` is RM2,000 per month), validates comma grouping/currency/frequencies/rental terms, and uses rental-specific disagreement tolerances. Whole-unit rental status requires positive structured fields, not mere absence of room keywords; long-term tenancy is reported as unconfirmed unless the advertisement provides it.
- Added true pilot isolation (`--pilot` with separate databases/output, configured areas, hard request budget, no paid AI, retained raw samples), bounded reference/rent caps (`--reference-max-pages`, `--max-rent-projects`), and CLI contradiction guards.
- Verification now allocates to complete reachable segments before individual/QC fills; request budgets cover retries and extra IDs; actual requests and unique retained evidence are reported separately.
- History records sale/rent observation-id hashes, source-data hash, collection generation/scope, completeness and new-observation state. Rescoring, rent-only and reference-only runs cannot create historical months. Resume validates search parameters, parser/schema version, purpose, generation and area identity; purges use a stable generation watermark.
- Size bands are half-open continuous `[0,500)`, `[500,750)`, … with gap/overlap validation. Financial invariants and safe spreadsheet text export are enforced.
- Added `test_v311_release.py` (26 regression tests) and `test_v311_e2e.py` (positive synthetic production-path fixture). Current suite: **268 tests passing**.

### v3.1 upgrade — evidence-qualified screening

- Added explicit evidence states (`data_integrity_valid`, `semantic_price_status`, `project_identity_status`, `opportunity_eligible`, `price_reference_eligible`, `rent_estimate_eligible`, `investment_data_eligible`, `project_rank_eligible`, `material_review_required`, `verification_status`, `eligibility_reasons`) and one shared qualification function used by individual and project ranking.
- Added provenance-aware price/area/bedroom parsing: raw primary/display/fallback prices, parser version, payload hash, source observation time, currency/payment frequency, semantic price types and sqm/sqft validation.
- Split ACQUISITION and MARKET_REFERENCE searches; `include_price=False` now genuinely omits both price parameters and reference observations are stored separately.
- Rebuilt rent storage around canonical project associations and subject-aware compatible-unit estimation (bedroom, layout, property type, ±20% inclusive area, freshness, independent rental units). MEDIUM/HIGH confidence only by default; the 5% haircut is applied once.
- Added an independent reference engine with same-project/nearby-project hierarchy, transaction support when supplied, small-sample review, cluster-contamination review and order-invariant processing.
- Made credibility clause-aware and multilingual; separated hard flags, unresolved semantics, anomalies, ordinary scarcity and material review. Added `data_integrity_audit.csv`, `rental_match_audit.csv`, `market_reference_comparables.csv` and retained rejected raw search cards.
- Added evidence levels/freshness statuses, offline cache restore/expiry, 50/30/20 detail budget and validated AI price corrections (`verification.ai.auto_apply_corrected_price` default false).
- Rebuilt project ranking as segment-first with agent concentration before the five-unit minimum, live-active/detail gates, per-unit and median gross-yield caps, positive-wealth requirements, unattractive/unresolved categories and near-median representatives.
- Added `expected_collected_rent` tax mode, full wealth-creation decomposition, loan schedule reconciliation, capital efficiency, legacy bridges and new financial output fields.
- Added qualified-history semantics, segment snapshots, collection coverage fields and adaptive extra rent pages within a request budget.
- Added tests T01–T78 in `backend/tests/test_v31_remediation.py`; the complete suite now has **241 passing tests**.

### v3.0 upgrade — credibility, selective verification and project history

- Added a deterministic English/Malay/Chinese credibility and fraud-risk engine with comparable-price median/MAD/IQR statistics, price-anomaly bands, auction/room/bait/clickbait detection, inactive/invalid checks and evidence fields.
- Added Stage-2 listing detail inspection and selective Stage-3 DeepSeek JSON review. Verified detail pages, AI budgets/retries/content-hash plus listing-ID caching, no-key fallback, TLS CA support and no browser assumption are in `backend/verification.py`.
- Preserved the legacy `total_score`; added v3 `revised_investment_score`, `adjusted_score = revised × credibility/100`, positive-net-worth default filtering and 5-year net-worth weight (30%).
- Added append-only monthly snapshots, canonical project/unit IDs, unit-token dedup, project history and `best_project_ranking.csv`.
- Added `suspicious_listings.csv`, `verification_audit.csv`, `project_history.csv`, `best_project_ranking.csv` and optional `rental_yield_v3.xlsx` with a **Best Projects** sheet.
- Added stronger tests: 161 unit tests currently cover credibility false positives, auction/room/bait parsing, multilingual terms, price-anomaly bands, conservative unit IDs, history dedup, AI fallback/caching/retries, project aggregation and historical consistency.

See [docs/MARKET_DATA_2026-12.md](docs/MARKET_DATA_2026-12.md) for evidence, commands and sources.

**Data-collection bugs fixed**

- Keyword URLs now use PropertyGuru's real `freetext` parameter. `_freetextDisplay` alone is only a label: a one-page test for "Sentul" returned **237,554** sale results nationwide instead of **1,733** filtered results; rent returned **146,883** instead of **1,802**. This was the root cause of the old coverage gap (47 of 154 area entries had sale data) and of mislabelled listings.
- District discovery results are now actually passed into the sale scraper. Previously the result of `discover_all_districts()` was discarded every run and `load_district_cache()` always returned `{}`.
- Sale parsing now handles the current PropertyGuru card schema, where bedrooms/bathrooms are nested inside arrays and build year/tenure/property type are in `listing-card-v2-*` features. Those fields were silently missing after PropertyGuru changed its JSON shape.
- Rent search is now a direct project keyword search instead of re-scraping up to five pages of a whole district for every project. Property matching is conservative and state/area/project-name mismatches no longer merge unrelated buildings.
- The rent cache is validated and has a TTL. Invalid "monthly rents" above RM50,000, implausible rent-per-sqft, sale cards and cross-project aliases are rejected. A legacy v1 cache is backed up and reset rather than silently reused.
- The seven area names that exist in both KL and Selangor (Ampang, Batu Caves, Cheras, Gombak, Kepong, Sentul, Ulu Kelang) no longer collide in the resume state or discovery map.
- Rent cache is no longer used forever. Monthly runs refresh projects older than `rent_cache_ttl_days`.

**New analysis columns (December 2026)**

- `ChatGPT Verification Prompt` — copy-ready due-diligence prompt with the listing facts, calculations, assumptions and a request to verify reality/availability and return a PROCEED/STOP verdict.
- `Estimated Monthly Net Worth Improvement (First 5 Years) — RM` — five-year average monthly net-worth improvement after interest, taxable operating costs and amortised acquisition/renovation costs. Negative values and missing-data flags are intentional.

**Financial-model bugs fixed**

- `net_yield_pct` is now **net operating income / purchase price**. The old formula divided cash flow *after loan repayment* by the down payment, producing absurd results such as 63.79% "net yield" on a listing whose gross yield was 16.44%.
- Cash-on-cash return is calculated separately and uses cash invested = down payment + MOT, loan stamp duty, legal fees and valuation.
- Acquisition costs, a +100 bps mortgage stress test, DSCR and a 5% asking-to-achieved rent haircut were added.
- Project-wide median rent is no longer silently used for a missing bedroom count. Same-bedroom comps are preferred; otherwise a rent-psf × floor-area fallback is used with low confidence or the listing is left unscored.
- The price comparison excludes the subject listing and uses same-project/same-bedroom comparables. The old version compared the listing with a median that included itself.
- Weights must now be present and sum to 1.0. Missing build year is neutral rather than the worst possible building.
- Scoring thresholds are calibrated to 2026 market evidence: high-rise gross yields around 3–5%, net yields often compressing to 1.5–3% after costs.
- Rent-psf fallback is disabled for 4BR+ units and gross yields above 15% are flagged and kept out of the default individual shortlist. In the v3 pass, 379 candidate detail pages were checked: 44 were active and 335 had already redirected/been removed. DeepSeek additionally flagged the old #1 Star Residences Two as materially misrepresented.

## Quick start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # optional: add DEEPSEEK_API_KEY / BRAVE_SEARCH_API_KEY

cd backend
python scraper.py --dry-run             # discover codes and preview, no scraping
python scraper.py                       # full scrape + rent + v3 verification stages
```

The full run can take a long time because it crawls every page with a polite delay. Test first:

```bash
python scraper.py --max-areas 3 --verbose
```

Useful targeted commands:

```bash
# Refresh project rents only, using the existing sale database
python scraper.py --skip-sale --refresh-rent

# Recompute all metrics/CSVs from the existing databases, no network
python scraper.py --rescore-only

# Also collect separate market-reference asking prices without the RM100k–1m
# acquisition budget filter (opt-in; bounded pages/budget)
python scraper.py --scrape-reference

# Executable targeted collection (v3.1.3): read the canonical plan CSV and
# collect ONLY its planned canonical project/segment targets.  No global
# district discovery, no full acquisition scrape, paid AI disabled.  Rental
# and dedicated unrestricted reference search run before detail-page requests;
# the mandatory request budget counts every retry and extra page.  The first
# run can be limited to the top five plans with --targeted-plan-limit 5.
python scraper.py --execute-targeted-plan output/targeted_collection_plan.csv \
  --request-budget 45 --targeted-plan-limit 5
# Continue the remaining plan rows with the remaining aggregate budget.
python scraper.py --execute-targeted-plan output/targeted_collection_plan.csv \
  --request-budget 135

# Recompute, inspect cached/selected detail pages and run selective DeepSeek
# review when DEEPSEEK_API_KEY is available (no network if everything is cached)
python scraper.py --rescore-only --verify-shortlist

# Resume/pick up incomplete areas without restarting completed ones
python scraper.py --resume

# Isolated, bounded live pilot (separate pilot/ DBs + output, no paid AI)
python scraper.py --pilot --scrape-reference --refresh-rent

# Full command with operator-bounded portal depth (records CAPPED honestly)
python scraper.py --scrape-reference --refresh-rent \
  --max-sale-pages-per-area 3 --reference-max-pages 2 --max-rent-projects 200

# Retry one area (partial-name match) and refresh its stale rents
python scraper.py --area "Bangsar"

# Route through a proxy
python scraper.py --proxy http://127.0.0.1:8080

# Tests
cd ..
python -m unittest discover -s backend/tests -v
```

Run commands from the project root or from `backend/`; the scripts resolve the project root from their own file location. A full run automatically performs the budgeted detail/AI stages; `--rescore-only` stays offline unless `--verify-shortlist` is explicitly added. API keys are read from environment variables (a local ignored `.env` is loaded by the CLI). DeepSeek is never assumed to browse; a separate Brave key/provider is required for web search.

## Pipeline

```
                    cities.json (state, area)
                          │
                          ▼
             discover_districts.py  ──► live {state::area: district code}
              (20 generic search pages; no code cache)
                          │
                          ▼
 config.yaml ───────► scraper.py ───────────────┐
                          │                      │
          ┌───────────────┼────────────────────┐ │
          ▼               ▼                    ▼ ▼
   sale listings       rent refresh        rent cache/stats
   (resume state)      (direct project     (TTL + confidence)
          │               keyword search)       │
          └───────────────┬──────────────────────┘
                          ▼
              canonical project identity + compatible whole-unit rent
                          │
             ┌────────────┴────────────┐
             ▼                         ▼
          loan.py                   score.py
  cash flow / net yield /     7-component weighted
  cash-on-cash / DSCR         shortlisting score
             │                         │
             └────────────┬────────────┘
                          ▼
        all_sales_listings.csv     (scored, including low-confidence rents)
        unscored_sales_listings.csv (no clean rent / marketing-title cards)
        top_shortlist.csv          (v3 credible, active, positive-NW, top N)
        best_project_ranking.csv   (project medians + provisional history)
        project_segment_ranking.csv (stable segment-level statistics)
        opportunity_watchlist.csv  (unresolved but not invalid)
        market_reference_comparables.csv (independent reference evidence)
        data_integrity_audit.csv   (full provenance + rejection reasons)
        rental_match_audit.csv     (compatible-rent trace)
        suspicious_listings.csv    (risk penalties + evidence)
        project_history.csv        (qualifying independent monthly observations)
        verification_audit.csv     (deterministic + detail + AI)
        all_rentals_listings.csv   (raw clean rent listings for traceback)
        area_progress.csv          (154 state-qualified areas, codes, counts)
        run_metadata.json          (data dates, assumptions, warnings)
```

### Collection details

- **Sale pages:** ACQUISITION uses district code when available, otherwise `freetext=<area>`; property types APT/CONDO/FLAT/SRES; RM100k–1m; built from 2009 onward. MARKET_REFERENCE omits the investor budget filter and writes to `sale_reference_listings`; it is never mixed into acquisition shortlists.
- **Rent pages:** direct `freetext=<project>` search, then strict project/location matching. A subject-aware estimator requires whole-unit long-term monthly rentals, matching bedrooms/property/layout type, an inclusive ±20% floor-area band, freshness and independent rental units. Project-wide rent-PSF fallback is not a qualified estimate. Promising projects with insufficient high-confidence rent evidence may fetch additional pages within `scraper.adaptive_rent_request_budget`.
- **Freshness:** sale state is resumed with `--resume`; completed areas are skipped. Rent projects are refreshed after `scraper.rent_cache_ttl_days` (default 31).
- **De-duplication:** confirmed duplicates are identical listing IDs, URLs or reliable physical-unit identifiers (explicit unit token/photo hash). Equal price/bedrooms/area is no longer a duplicate. Possible duplicates are reported, and conflicting equally credible prices are flagged rather than resolved by the cheapest ad or a score.
- **Quality filters:** price semantics (whole-unit / starting / auction / deposit / instalment / rent / room-partial / unknown), currency and payment frequency, area-unit validation, bedroom-text preservation, sale-vs-rent type codes, canonical project identity, reference eligibility and freshness. Unscored/rejected observations remain in audit outputs; nothing is silently discarded.

## Current snapshot (16 December 2026)

- 26,900 sale rows in the database → 26,900 unique listing IDs retained by the corrected deduplication (no price/bedroom/area fingerprint collapse). **0 scored**, 26,900 unscored: the legacy rent observations have no recorded whole-unit/frequency semantics and the legacy sale rows lack many transaction/unit provenance fields, so v3.1 does not auto-qualify them.
- **12,944 rent observations across 958 projects** were migrated and preserved for audit as `legacy_v2_unverified`. The migration is idempotent and creates `.v2-backup-*.db` / `.v3-backup-*.db` snapshots before changing the schema; legacy observations retain unknown whole-unit/frequency semantics and never auto-qualify.
- Evidence states: **26,511** opportunity-eligible (unresolved, retained for investigation), **0** data-integrity-valid under the strict legacy snapshot, **0** rent-estimate-eligible, **0** investment-data-eligible, **0** project-rank-eligible, **877** material-review rows.
- Deterministic credibility flags: 1,214 suspicious/rejected rows, comprising 25,688 `LOW`, 691 `MEDIUM`, 132 `HIGH` and 389 `CRITICAL` risk rows; these are ordering signals, not probabilities.
- Cached Stage-2 detail evidence: **379** records restored with original timestamps → **44 active**, **335 inactive/redirected**; no new detail or AI calls were made by `--rescore-only`.
- **0** default shortlist candidates, **0** ranked projects/segments, **0** qualifying historical months. All 1,362 project/segment candidates are exported unranked with exact qualification reasons.
- The old v3.0 shortlist of 15 rows is historical only and is **not** a current v3.1 recommendation. The old Sunway/TRX-style anomalies are now excluded by mechanism: no compatible rent, no qualified reference, no active matched detail and no qualified history.
- Sale snapshot: 210 days old; only 47/154 state-qualified area entries covered. The empty ranking is the correct outcome for this stale, incomplete snapshot. Obtain fresh sale and rent observations before ranking; never relax the gates merely to populate a top-20 table.

See [docs/V3_1_REMEDIATION_REPORT.md](docs/V3_1_REMEDIATION_REPORT.md) for the full before/after counts, test results, migration evidence and remaining hypotheses.

## Financial definitions

All loan rates and cost percentages are annual unless noted.

```
Gross yield      = annual estimated rent / purchase price
Net yield        = net operating income / purchase price
Cash-on-cash     = annual after-tax cash flow after debt service / invested capital
                   (invested capital includes acquisition costs and, for the
                   v3.1 recurring metric, renovation/furnishing)
Legacy net cash flow = monthly rent - operating costs (excluding sinking fund)
                       - monthly loan instalment  [pre-tax, preserved]
Recurring after-tax cash flow =
                   expected collected rent - all recurring operating costs
                   (including sinking fund) - mortgage - rental income tax
Net operating income (NOI)
                 = monthly rent - maintenance - repairs - vacancy -
                   property tax/insurance - management/agent fee
Cash invested    = down payment + transfer duty + loan stamp duty +
                   SPA/loan legal fees + valuation (+ renovation where applicable)
DSCR             = monthly NOI / monthly loan instalment
```

Acquisition costs use standard Malaysian tiers: MOT 1% on the first RM100k, 2% on the next RM400k, 3% on the next RM500k, 4% above RM1m; loan stamp duty 0.5%; SRO-scale legal fees of 1.25% on the first RM500k and 1% thereafter (minimum RM500 per instrument), plus 8% SST; RM1,000 valuation estimate. First-home stamp-duty exemptions are **not** assumed.

The legacy pre-tax cash-flow columns deliberately exclude investor-specific rental income tax and renovation. The v3.1 recurring after-tax cash flow and five-year wealth-creation fields model rental income tax and an assumed renovation allowance separately. Taxable rental income depends on residency and total income; set the owner marginal rate in `config.yaml` for your circumstances. This is a modelling assumption, not personal tax advice.

## Five-year wealth-creation column

The second analysis column is the **average monthly modelled wealth creation over months 1–60**, in ringgit:

```
MortgagePayment_t = Interest_t + Principal_t
PreTaxCF_t = CollectedRent_t - RecurringOperatingCosts_t - MortgagePayment_t
AfterTaxCF_t = PreTaxCF_t - RentalIncomeTax_t
WealthCreation_t = AfterTaxCF_t + Principal_t
                   - (acquisition + renovation) / 60
```

It does **not** expense loan principal or the down payment: principal converts cash into equity, while the down payment is an asset swap. The wealth metric is a modelled wealth-creation measure, not IRR or CAGR, and not a claim about actual returns. Zero capital appreciation and no separately recognised renovation residual value are assumed. Negative values are allowed.

Assumptions in `config.yaml` (`net_worth_5y`):

- owner marginal rental-income tax: **25%** on positive taxable rental income after loan interest and eligible operating deductions. The default `tax_model: expected_collected_rent` reduces expected receipts by the vacancy buffer once and does not double-count it as an expense. `full_contract_rent_conservative` reproduces legacy full-contract-rent taxation. Rental losses are ring-fenced at zero tax. Non-resident owners can switch to 30%;
- sinking fund: **10%** of maintenance;
- renovation/furnishing allowance: **RM30 psf**, spread with all acquisition costs over 60 months;
- assessment tax, quit rent and insurance: the existing RM150/month combined cost in `costs.tax_insurance_monthly`;
- loan: existing reducing-balance rate, tenure and LTV; 0% appreciation.

In the stale v3.1 snapshot, all 26,900 rows are unscored and therefore carry explicit `MISSING — ...` flags rather than invented rent, tax or wealth values.

## ChatGPT verification prompt column

`ChatGPT Verification Prompt` is added to each property-listing CSV row (scored, shortlisted and unscored). It is a self-contained prompt containing the listing URL/ID, price, area, specs, rent evidence and confidence, yield/ROI/net-worth calculations, financing and tax assumptions, live-check status and shortlist flags. It instructs the model to:

- verify that the listing, agent and unit are real and still available;
- reject/flag **lelong/bank auction, fake, duplicate, bait-priced, clickbait and guaranteed-return** listings;
- check price, psf, bedrooms, tenure, maintenance and rent against current web sources;
- recalculate yield, ROI and (where available) five-year net worth;
- return `STATUS`, `YIELD & ROI`, `RED FLAGS`, `SHOULD I PROCEED TO THE NEXT STEP`, and sources with access dates.

Unscored rows explicitly tell the model that no reliable rent/net-worth estimate is available and not to invent one.

## Market calibration used

Details and citations: [docs/MARKET_DATA_2026-12.md](docs/MARKET_DATA_2026-12.md).

| Assumption | Value used | Why |
|---|---|---|
| Overnight Policy Rate | 2.75% | BNM's final 2026 MPC left the OPR at 2.75%; 3M KLIBOR was 3.75% on 11 Dec 2026 |
| Base effective home loan | 4.10% | SBR-linked effective rates commonly observed around SBR + 1.35%; BSN's published example is 4.10% |
| Stress mortgage rate | 5.10% | +100 bps affordability test |
| Down payment / tenure | 10% / 35 years | Configurable, standard Malaysian owner-occupier/investor scenario |
| Gross high-rise yield context | 3–5% | Savills/StarProperty 2Q2026 Klang Valley data |
| Net high-rise yield target | 3.0% = score 10 | The Edge (Feb 2026) reports net yields compressing to about 1.5–3% |
| Rent haircut | 5% | Asking rent is not achieved rent |
| Vacancy / repairs | 1 month per year / 5% of rent | Conservative recurring buffers |
| Maintenance | RM0.40 psf SR, RM0.35 condo, RM0.25 apartment, RM0.15 flat | Configurable assumptions; actual JMB fees vary and can be much higher |
| Management/tenant placement | 0% / 0 months | Self-manage default; add your actual costs |

The LRT3 Shah Alam line opened on 29 June 2026, so area connectivity scores were reviewed for that network. They are area-level proxies, not door-to-door station distances.

## Scoring

Each component is normalised 0–10; final score = weighted sum. Weights live in `config.yaml`.

| Component | Weight | Normalisation |
|---|---:|---|
| Net cash flow estimate | 25% | RM0 → 0, RM500/month → 10 |
| Net rental yield | 20% | 0% → 0, 3% net yield → 10 |
| Rental demand proxy | 15% | 0 retrieved project rent listings → 0, 20+ → 10 |
| Price vs comparable listings | 15% | 20% below same-project/bedroom median → 10, 20% above → 0 |
| MRT/LRT/job-hub access | 10% | Curated area proxy 0–10 |
| Competition / comparable supply | 10% | ≤5 similar listings → 10, ≥30 → 0 |
| Building quality proxy | 5% | Build year 2026 → 10, 2008 → 0; missing year → neutral 5 |

`rental demand` is only a liquidity proxy based on retrieved active rental listings; it is not occupancy. A large rental pool can also signal oversupply. With the default one-page direct project search, at most 20 matching listings are retrieved, so 20 is the saturation point for full credit. "Building quality" is really a building-age proxy until management/condition data is available.

The legacy `total_score` above is preserved for comparison. The v3 ranking uses:

| Component | Weight |
|---|---:|
| Five-year average monthly net-worth improvement | 30% |
| Recurring after-tax cash flow | 20% |
| Net rental yield | 15% |
| Cash-on-cash return | 10% |
| Rental market evidence (depth + confidence) | 10% |
| Interest-rate stress resilience | 10% |
| Connectivity + building-age proxy | 5% |

`adjusted_score = revised_investment_score × credibility_score / 100`. The old below-market price reward is gone. Default `top_shortlist.csv` eligibility requires shared `investment_data_eligible` (semantic whole-unit price, supported identity, active matched detail, MEDIUM/HIGH compatible rent, freshness, yield cap and no material review), positive five-year wealth creation and at least 60% positive wealth creation at project level. Negative-NW/unattractive data-qualified rows and unresolved opportunities remain in their own audit/watchlist outputs. Project ranking is segment-first and requires five independent units and five independent compatible rentals after agent/source concentration (40% cap; three known agents), live-active detail evidence, per-unit and median gross-yield caps, and a positive median wealth-creation requirement.

## Outputs

| File | Description |
|---|---|
| `output/all_sales_listings.csv` | Scored sale listings with conservative compatible rent, full cost/yield/cash-flow/stress metrics, scoring components, evidence states, the ChatGPT verification prompt and five-year wealth-creation column |
| `output/unscored_sales_listings.csv` | Listings without qualified rent or other required evidence; reason, prompt and explicit `MISSING` net-worth flag |
| `output/top_shortlist.csv` | Top evidence-qualified, live-active, positive-wealth candidates (empty in the stale v3.1 snapshot) |
| `output/best_project_ranking.csv` | Best project = strongest qualifying segment; all projects, including unranked candidates with exact reasons, remain visible |
| `output/project_segment_ranking.csv` | Full stable segment table (project + bedrooms + layout + property class + fixed size band), ranked only when qualified |
| `output/opportunity_watchlist.csv` | Unresolved but not invalid individual opportunities retained for investigation, never ranked |
| `output/market_reference_comparables.csv` | Subject-level independent reference evidence: basis, counts, excluded IDs, reference PSF/price and anomaly |
| `output/data_integrity_audit.csv` | Full provenance, parser decisions, identity, semantic classification, reference membership, eligibility and rejection reasons; retained rejected raw cards are appended |
| `output/rental_match_audit.csv` | Compatible-rent subject match audit: sample counts, areas, estimators, confidence, matched IDs and exclusion reasons |
| `output/suspicious_listings.csv` | Suspicious rows, risk penalties and supporting evidence |
| `output/project_history.csv` | Qualifying independent monthly project/segment observations only |
| `output/verification_audit.csv` | Deterministic, detail-page and AI verification results, including evidence level and freshness status |
| `output/rental_yield_v3.xlsx` | Optional workbook with Best Projects (concise), Project Segments, Top Shortlist, Opportunity Watchlist, Project History, Data Quality, Suspicious Listings and Verification Audit sheets |
| `output/all_rentals_listings.csv` | Raw rent observation trace with canonical project association, whole-unit/frequency semantics, source URL, agent and observation time |
| `output/area_progress.csv` | State-qualified area coverage: district code, counts, coverage status, pages, rejected counts, search-parameter hash and observation time |
| `output/run_metadata.json` | Generation time, data-age ranges/warnings, evidence-state counts, coverage, configuration hash and assumptions |

Key CSV columns include `monthly_rent` (qualified contract rent after the haircut applied exactly once), `raw_median_asking_rent`, `estimated_contract_rent`, `compatible_rent_count`, `independent_rent_count`, `rent_basis`, `rent_confidence`, `rent_estimate_eligible`, `rent_exclusion_reason`, `gross_yield_pct`, `net_yield_pct`, `cash_on_cash_return_pct`, `dscr`, `stress_net_monthly_cash_flow`, `recurring_after_tax_cash_flow`, `average_monthly_wealth_creation_5y`, `total_initial_cash_invested_including_renovation`, all acquisition-cost components, evidence states, `credibility_score`, `risk_level`, `risk_reasons`, `risk_evidence`, independent reference fields, verification evidence level/freshness, canonical project/unit IDs, legacy and v3 scores and `eligibility_reasons`. Project/segment rows additionally expose included and excluded sale listing IDs with reasons, compatible rental listing IDs, price-reference evidence IDs, tax model, rent haircut, model version and configuration hash for traceback.

Stage-2 detail checks set `listing_status` (`active`/`inactive`/`price_changed`) and `verification_freshness_status` (`ACTIVE`/`INACTIVE`/`PRICE_CHANGED`/`CHECK_FAILED`/`NOT_CHECKED`), retain the original detail timestamp and evidence, and distinguish `SEARCH_CARD_ONLY`, `LIVE_PAGE_ONLY`, `DETAIL_FIELDS_MATCHED`, `AGENT_CONFIRMED` and `DOCUMENT_CONFIRMED`. A URL being accessible is not proof of availability, achievability, seller authority or a signed tenancy. The top shortlist is not padded to 20 if too few listings pass.

## Configuration

`backend/config.yaml` controls:

- sale price/year filters, request delays, retry limits, keyword page cap and adaptive rent-page budget;
- rent cache TTL, direct-search page cap, adaptive page budget, compatible-area tolerances, confidence thresholds and estimator-disagreement threshold;
- loan rate, stress rate, down payment, tenure;
- maintenance fee tiers, repairs, vacancy, tax/insurance, management and tenant-placement costs;
- acquisition-cost assumptions and SST;
- five-year net-worth owner tax rate, sinking-fund share, renovation allowance, analysis window, `tax_model` and the enforced zero-appreciation assumption;
- rent haircut and shortlist confidence/size;
- gross-yield plausibility cap and detail/AI verification budgets, cache TTL and candidate limits;
- v3 investment weights, credibility penalty bands/groups, project-ranking segment size bands, weights/thresholds, agent concentration and live-active/positive-wealth gates;
- independent reference hierarchy counts/ages, small-sample discount, cluster ratios and cross-segment diagnostic ratio;
- data-quality freshness/disagreement thresholds and verification detail/AI budgets (including `auto_apply_corrected_price: false`);
- scoring weights, thresholds and area connectivity proxies;
- market reference values and source links shown in `run_metadata.json`.

Invalid types, percentages, threshold ordering, contradictory settings and weights fail fast in `config_validation.py`. `config.yaml` is the single source of truth; the top-level `shortlist` section is authoritative and the overlapping legacy `ranking.shortlist` block is rejected.

## Configuration red flags to avoid

- Do **not** use `_freetextDisplay` as the only keyword filter. Use `freetext`.
- Do **not** pass both `districtCode` and `freetext` for project searching; PropertyGuru can drop the keyword and return the whole district.
- Do **not** treat the old rent cache as valid. It contained sale prices, cross-project aliases and mislabelled monthly rents. The tool now backs it up and rebuilds it.

## Project layout

```
RentalYield/
├── PRD.md
├── readme.md
├── requirements.txt
├── docs/
│   ├── MARKET_DATA_2026-12.md
│   └── V3_RANKING_CHANGES_2026-12.md
├── backend/
│   ├── scraper.py              # orchestrator, metrics, CSV outputs
│   ├── pg_common.py            # URL, Next.js JSON, feature and name helpers
│   ├── discover_districts.py   # live district-code discovery
│   ├── rent_proxy.py           # rent search, validation, cache and lookup
│   ├── loan.py                 # amortisation, acquisition costs, cash flow
│   ├── net_worth.py            # 5-year reducing-balance net-worth engine
│   ├── analysis_columns.py     # AI verification prompt + net-worth output columns
│   ├── score.py                # 7-component scoring engine
│   ├── credibility.py          # deterministic risk + comparable anomalies
│   ├── identity.py             # canonical project/unit identifiers
│   ├── verification.py         # detail pages + DeepSeek client
│   ├── history.py              # append-only snapshots + caches
│   ├── ranking_v3.py           # credibility-adjusted ranking
│   ├── project_ranking.py      # project medians/history
│   ├── v3_pipeline.py          # orchestration
│   ├── excel_export.py         # optional workbook
│   ├── config.yaml
│   ├── cities.json
│   ├── COMMANDS.txt
│   ├── discover_all_codes.py   # bulk discovery helper
│   └── tests/                  # unittest suite
├── output/                     # generated results
├── scrape_state.db             # state + sale listings
├── rent_cache.db               # clean rent listings + cache
└── market_history.db           # append-only snapshots + verification caches
```

## Verification checklist before acting on a shortlist

1. Re-run a full sale scrape (this repo's checked-in sale data is a May 2026 snapshot).
2. Open the listing URL and confirm the unit is still available and the asking price.
3. Verify maintenance/sinking fund, parking, furnishing and management quality directly.
4. Pull actual transacted prices (Brickz/EdgeProp/JPPH) and actual signed rents/occupancy where available.
5. Stress-test the loan at +100 bps and with a realistic vacancy/repair budget.
6. Model your own income-tax position and exit costs, which this screener intentionally excludes.

## License / disclaimer

Personal research tool. PropertyGuru's terms, robots policy and local law apply to any scraping. Use a polite request rate and do not redistribute scraped listings. Nothing here is financial, tax or legal advice.
