# PRD: PropertyGuru Rental Yield Scraper & Shortlist Engine

**Version:** 2.1
**Date:** 2026-12-16
**Scope:** Kuala Lumpur and Selangor residential apartments, condominiums, flats and service residences priced RM100,000–RM1,000,000 (configurable)

## 1. Purpose

Build a repeatable screening system that:

1. Collects sale and rent listings from PropertyGuru Malaysia for KL and Selangor.
2. Estimates rental income from **comparable same-project** rent listings.
3. Calculates operating cash flow, net yield, cash-on-cash return, acquisition costs, DSCR and a +100 bps stress case.
4. Scores and ranks listings with configurable weights.
5. Produces a shortlist for human verification.

The system narrows hundreds or thousands of listings to a manageable shortlist. It does **not** replace transacted-price checks, site visits, tenancy verification, legal due diligence or tax advice.

## 2. Data sources

### 2.1 Sale search

```
https://www.propertyguru.com.my/property-for-sale
  ?listingType=sale
  &page=<N>
  &districtCode=<code>            # when a live code exists
  &propertyTypeGroup=N
  &propertyTypeCode=APT&propertyTypeCode=CONDO&propertyTypeCode=FLAT&propertyTypeCode=SRES
  &isCommercial=false
  &minPrice=100000&maxPrice=1000000
  &minTopYear=2009&maxTopYear=<current year>
```

When no district code exists, replace `districtCode` with `freetext=<area name>`.

**Critical:** `_freetextDisplay` is not a filter. It is only a display label. Using it without `freetext=...` returns nationwide results (measured in December 2026: 237,554 sale results for "Sentul" instead of 1,733; 146,883 rent results instead of 1,802). Do not pass a district code and a project keyword together when a project-specific result is required.

### 2.2 Rent search

```
https://www.propertyguru.com.my/property-for-rent
  ?listingType=rent
  &page=<N>
  &freetext=<project name>
  &propertyTypeGroup=N
  &propertyTypeCode=APT&propertyTypeCode=CONDO&propertyTypeCode=FLAT&propertyTypeCode=SRES
  &isCommercial=false
  &minTopYear=2008&maxTopYear=<current year>
```

The current implementation searches each unique sale project directly. A rent listing is accepted only if its normalised project name matches the project conservatively.

### 2.3 Extract shape

The page's `__NEXT_DATA__` script contains:

```
props.pageProps.pageData.data.listingsData[*].listingData
```

Important fields:

- `id`, `localizedTitle`, `fullAddress`, `url`, `price.value`, `bedrooms`, `bathrooms`, `floorArea`
- `listingFeatures`: nested arrays and objects. Current card-v2 IDs include `listing-card-v2-bedrooms`, `-bathrooms`, `-area`, `-unit-type`, `-tenure`, `-build-year`.
- `badges`, `additionalData.districtText`, `additionalData.regionText`, `additionalData.districtCode`
- `typeCode`: `SALE`/`RENT` (used to reject promoted cards of the wrong transaction type)
- `gaProduct.price` is only a fallback; the primary source is `listingData.price.value`.

The old parser skipped array feature entries, so build year, property type and tenure were silently empty after PropertyGuru's card change.

## 3. Functional scope

### In scope

- KL and Selangor areas from `cities.json` (154 state-qualified entries; 147 unique area names).
- Sale and rent listing collection with polite delays and retry/resume.
- Live district-code discovery from generic search pages; no hardcoded cache file.
- Project + bedroom rent estimates with sample-size confidence.
- Financial calculations and configurability.
- Per-listing AI verification prompt and five-year average monthly net-worth improvement.
- Audit outputs: scored, unscored, rent trace, area progress, run metadata.
- Unit tests.

### Out of scope

- Transaction/actual sold prices (Brickz/EdgeProp/JPPH), actual signed rents or occupancy.
- Building management quality, site inspection, title/legal searches.
- Mortgage eligibility, DSR, income tax, RPGT and exit costs.
- Short-stay/Airbnb compliance.
- iProperty or other portals.

### Geography keys

Seven names exist in both states: Ampang, Batu Caves, Cheras, Gombak, Kepong, Sentul, Ulu Kelang. Resume state and discovery codes are keyed as `state::area`; using area name alone incorrectly merged these entries.

## 4. Pipeline

```
PHASE A — DISCOVER
  Read cities.json; scrape generic sale search pages to extract current district names/codes.
  Match area names: exact → parenthetical → comma part → guarded fuzzy substring.
  Store results by state::area. No district cache file.

PHASE B — SALE SCRAPE
  For each state/area:
    - Use district code if available; validate that page 1 has results.
    - If the code returns zero results, fall back to freetext.
    - Use freetext only for areas without a code.
    - Parse current card schema; validate price/area/type/region.
    - Upsert sale listings and page-completion state.
    - On a completed full (non-resume) refresh, purge listings for that area
      that were not seen after the run start.

PHASE C — RENT REFRESH
  Create v2 rent schema (legacy v1 cache backed up and reset).
  Unique non-marketing sale projects are searched directly by project keyword.
  Skip projects searched within rent_cache_ttl_days unless --refresh-rent.
  Accept only type RENT, plausible rent/area, conservative title matches.
  Remove bedroom-group outliers; store raw records plus per-bedroom/project caches.

PHASE D — JOIN & SCORE
  Deduplicate sale listings before statistics.
  For each sale listing, look up rent:
    1. same project + same bedroom median;
    2. otherwise same-project median rent psf × subject floor area (≥3 samples,
       only for 3 bedrooms or fewer);
    3. unknown bedrooms only: project-wide median (n≥2).
  Apply 5% rent haircut; calculate costs, financing, acquisition costs, stress case.
  Calculate comparable price/supply statistics excluding the subject listing.
  Score 7 components and total.

PHASE E — OUTPUT
  Write scored, unscored, shortlist, rent trace, area progress and run metadata.
  Optional --verify-shortlist walks ranked eligible candidates, fetches their
  listing pages and publishes only listings still live at the same asking price.
  Add the ChatGPT verification prompt and five-year net-worth column to every
  property-row output. Missing/invalid inputs are flagged, not filled.
```

### Resume and freshness

- `scrape_state` primary key: `(state, area_name, listing_type)`.
- `--resume` skips completed areas and continues incomplete areas from `last_page`.
- Without `--resume`, completed sale areas are re-scraped. Listings not seen in the refreshed area are purged after completion (only when the area run finishes, so an interrupted run does not delete evidence).
- Rent freshness is controlled by `rent_cache_ttl_days` (default 31). Search status, including "no matching rent listings", is stored to prevent repeated requests every run.
- Monthly expectations: full sale refresh and stale/forced rent refresh, then scoring. Current checked-in sale data is a May 2026 snapshot; see `output/run_metadata.json` for actual ages.

## 5. Financial model

### 5.1 Formulas

```
Gross yield (%)          = annual estimated rent / purchase price × 100
Net yield (%)            = annual NOI / purchase price × 100
Cash-on-cash (%)         = annual net cash flow after debt service / cash invested × 100
Net monthly cash flow    = monthly rent - operating costs - monthly loan instalment
NOI                      = rent - maintenance - repairs - vacancy - property tax/insurance - agent/management - tenant placement
Cash invested            = down payment + transfer duty + loan stamp duty + SPA/loan legal fees + valuation
DSCR                     = monthly NOI / monthly loan instalment
```

The old formula divided post-debt-service cash flow by the down payment and called it "net yield". That could report 63%+ net yields and was replaced.

### 5.2 Loan and stress

- Standard amortisation: `M = P × [r(1+r)^n] / [(1+r)^n − 1]`.
- Base case: 10% down payment, 35-year tenure, 4.10% effective rate (current SBR-linked example rate).
- Stress case: +100 bps (5.10%); same principal/tenure.
- 0% financing is supported (straight-line principal); negative rates are rejected.

### 5.3 Operating costs

- Maintenance by property type: Service Residence RM0.40 psf; Condominium RM0.35; Apartment RM0.25; Flat RM0.15; fallback RM0.35. Configurable; JMB fees vary widely.
- Repairs: 5% of rent. Vacancy: 8.33% (~1 month/year).
- Property tax, assessment/quit rent and insurance: RM150/month default.
- Management/agent fee: 0% default (self-manage).
- Tenant placement: 0 months/year default.
- Rent haircut: 5% from asking median to conservative achieved estimate.
- Income tax, RPGT and exit taxes are intentionally outside recurring cash flow.

### 5.4 Acquisition costs

Estimates at purchase:

- MOT: 1% first RM100k, 2% next RM400k, 3% next RM500k, 4% above RM1m.
- Loan stamp duty: 0.5% of loan.
- SPA legal fee and loan legal fee: SRO 2023 scale (1.25% first RM500k + 1% after), minimum RM500 each, plus 8% SST. No discount assumed.
- Valuation: RM1,000 default.
- First-home stamp-duty exemptions are not assumed. Foreign-buyer 8% transfer duty from 1 Jan 2026 is not modeled separately.

### 5.5 Five-year net-worth improvement

The separate output column **Estimated Monthly Net Worth Improvement (First 5 Years) — RM** is the average over months 1–60:

```
monthly net worth improvement =
    rent
  - reducing-balance loan interest
  - operating costs (maintenance, sinking fund, vacancy, repairs,
    assessment tax, quit rent, insurance, management/tenant placement)
  - rental income tax
  - (acquisition costs + assumed renovation cost) / 60
```

- Principal repayments and the down payment are not expensed; they convert cash to equity. Because principal is not deducted, it remains in net worth.
- Capital appreciation is 0% by instruction.
- Interest is taken from the reducing-balance amortisation schedule.
- Loan interest, assessment tax, quit rent, insurance, maintenance, sinking fund, repairs and management fees are eligible deductions in the tax estimate. Vacancy is an economic buffer, not a tax deduction.
- Rental income tax uses the configured owner marginal rate (default 25% for a resident individual) on positive taxable rental income; losses are ring-fenced at zero.
- Acquisition and assumed renovation costs are spread over 60 months. Renovation is a configurable RM30 psf assumption, not a scraped fact.
- Results may be negative. Missing or implausible inputs yield `MISSING — <reason>` rather than a fabricated number.

The AI verification prompt is one self-contained cell per listing. It includes the listing identity, URL, price/size/tenure, rent source and confidence, current live-verification status, gross/net yield and cash-on-cash ROI calculations, five-year net-worth calculation, financing/tax assumptions, and a request to verify the listing is real and active rather than lelong, fake, bait-priced or clickbait. It asks for a `STATUS`, corrected `YIELD & ROI`, red flags, `PROCEED TO NEXT STEP` verdict and source URLs. Unscored rows ask for authenticity only and explicitly prohibit inventing rent or net worth.

## 6. Scoring model

| Component | Weight | Score = 10 | Score = 0 |
|---|---:|---|---|
| Net monthly cash flow | 25% | ≥ RM500 | ≤ RM0 |
| Net rental yield | 20% | ≥ 3.0% (2026 market-calibrated) | ≤ 0% |
| Rental market depth | 15% | ≥ 20 retrieved project rent listings (one search page) | 0 |
| Price vs comparables | 15% | ≥20% below same-project/bedroom median psf | ≥20% above |
| MRT/LRT/job-hub access | 10% | Curated area proxy, max 10 | 0 |
| Competition / comparable supply | 10% | ≤5 similar sale listings | ≥30 |
| Building quality proxy | 5% | Build year 2026 | Build year 2008 |

Linear interpolation between endpoints. Missing build year is neutral (5). Weights are validated; they must be present, non-negative and sum to 1.0.

Comparable definition: same project and same bedroom count where at least 3 comparables exist; otherwise same project all bedrooms where at least 3 exist; otherwise price score is neutral. The subject listing is excluded from its own median and from the competition count.

`rental demand` is explicitly a liquidity proxy, not occupancy. A large rental pool can also mean oversupply. The default project search fetches one page (20 results), so counts above 20 are truncated and 20 is used as the full-credit point. "Building quality" is an age proxy, not an inspection.

### Confidence and eligibility

- Exact bedroom median: `low` at n=1, `medium` at n=2–4, `high` at n≥5.
- PSF fallback: `low` if project rent sample <10, `medium` if ≥10.
- Unknown-bedroom project median: `low`.
- `shortlist_eligible=yes` only when confidence meets `shortlist.min_rent_confidence` (default medium) and gross yield is below the 15% plausibility cap. Low-confidence rows and high-yield outliers remain in `all_sales_listings.csv` for audit but are excluded from `top_shortlist.csv`.
- Optional live verification marks checked candidates as `active`, `inactive`, `price_changed` or `check_failed`; only active, unchanged-price listings enter the verified shortlist.

## 7. Data quality rules

- Reject listing type mismatches (sale card in rent search and vice versa).
- Rent bounds: RM300–RM50,000; area 100–10,000 sqft; rent psf 0.20–50.00.
- Rent-psf fallback is limited to 3 bedrooms or fewer; larger units need a same-bedroom comp.
- Sale bounds: configured price band, area 100–20,000 sqft, allowed property types, KL/Selangor region only.
- Remove bedroom-group outliers outside 0.30×–3.00× the group median.
- Assertive project-name normalisation: strip common property words, ignore "@" location suffixes and non-numeric parentheticals, collapse repeated words; require an exact normalised match or a multi-word prefix covering at least half the longer name whose extra suffix has no number/phase/variant token. Two shared words or a phase-name prefix are not enough.
- Marketing-copy "project titles" are dismissed from rent search and scoring; those listings are reported as unscored with a reason.
- Duplicate listing IDs, URLs and unit fingerprints are removed before project medians and competition counts.
- Gross yields above 15% are flagged as likely data errors/tenant anomalies and excluded from the default shortlist.

## 8. Configuration

`backend/config.yaml` contains sale filters, crawl delays, rent TTL/sample settings, loan/stress rates, operating costs, acquisition costs, rent haircut, shortlist confidence, scoring weights/thresholds, connectivity proxies, market reference data and source URLs.

See [docs/MARKET_DATA_2026-12.md](docs/MARKET_DATA_2026-12.md) for the December 2026 calibration and citations. `config.yaml` is the single source of truth for formula inputs.

## 9. CLI

```bash
python scraper.py                         # full scrape + rent refresh + score
python scraper.py --resume                # skip completed sale areas
python scraper.py --dry-run               # discovery preview only
python scraper.py --max-areas 5           # limit sale areas (testing)
python scraper.py --area "Bangsar"        # sale-area substring filter
python scraper.py --skip-sale --refresh-rent
python scraper.py --rescore-only          # no network; recompute outputs
python scraper.py --rescore-only --verify-shortlist
python scraper.py --proxy http://...
python scraper.py --verbose
```

Rent-only operations still use every project found in the existing sale database; `--area` only filters the sale phase.

## 10. Outputs

| File | Purpose |
|---|---|
| `output/all_sales_listings.csv` | Scored sale listings with rent, financial and scoring columns |
| `output/unscored_sales_listings.csv` | Sale listings lacking clean rent or rejected marketing-title cards |
| `output/top_shortlist.csv` | Top eligible listings (default 20) |
| `output/all_rentals_listings.csv` | Clean raw rent records for traceback |
| `output/area_progress.csv` | All 154 state-qualified areas, codes, page progress and counts |
| `output/run_metadata.json` | Generation/data ages, assumptions, warnings and source links |

CSV rows carry `sale_scraped_at`, `rent_scraped_at`, `rent_basis`, `rent_confidence`, `rent_sample_count`, acquisition-cost components, stress metrics and `data_notes`. After live verification they also carry `listing_status`, `live_price` and `listing_verified_at`. Every property-row file also carries `ChatGPT Verification Prompt` and `Estimated Monthly Net Worth Improvement (First 5 Years) — RM`.

## 11. Testing

`backend/tests/` uses `unittest` and does not require network access:

- loan/amortisation/zero-rate/duty/legal-fee/acquisition/net-yield/cash-on-cash/stress;
- weight validation and all scoring boundaries;
- URL construction (freetext vs district), card-v2 feature parsing, project matching and marketing-title detection;
- rent parser rejection cases, outlier removal, medians, TTL, confidence, legacy-cache migration;
- state-key collision migration, deduplication and an end-to-end metrics/unscored split test;
- reducing-balance five-year net worth, tax treatment, negative results, capex amortisation, missing-data flags and prompt content.

Run:

```bash
python -m unittest discover -s backend/tests -v
```

## 12. Risks and limitations

| Risk | Mitigation / status |
|---|---|
| Asking rent ≠ achieved rent | 5% haircut; verify signed tenancy/actual rent |
| Asking price ≠ transacted price | Use Brickz/EdgeProp/JPPH before making an offer |
| Cloudflare / anti-scraping | cloudscraper; polite delays; retries; proxy option |
| Card schema changes | Nested feature parser + tests; monitor parse failures |
| Old/closed listings | Snapshot date in metadata; `--verify-shortlist` checks live listing pages and drops redirected/removed units; run a full sale refresh for the entire universe |
| Location-name ambiguity | Live discovery, state-qualified keys, region filter |
| Rent sample bias | Direct project search, exact-bedroom median, outlier filtering, confidence flags |
| Property management quality | Not scraped; site visit and management accounts needed |
| Tax position | Investor-specific; excluded, documented |
| Maintenance fee | Tier assumptions; actual JMB/MC statements needed |
| Market timing/interest rates | Configurable base/stress rates; review market data before decisions |

## 13. Future phases

- Transaction-price integration (Brickz/EdgeProp/JPPH).
- Actual signed-rent and occupancy datasets.
- MRT/LRT station GIS distance rather than curated proxies.
- Maintenance-fee extraction from listing descriptions.
- Web dashboard and scenario modelling (vacancy, rates, rent growth, tax).
- Automated monthly run notifications.
- Optional live availability check for shortlisted listings.

## 14. Change log

### v2.0 — 2026-12-16

- Correct keyword filtering (`freetext`), discovery wiring, state-qualified keys.
- Rewritten rent scraper/cache with validation, TTL, confidence and migration.
- Corrected net yield and added cash-on-cash, acquisition costs, stress test, DSCR.
- Current-card schema parser; marketing-title handling; correct comparable medians.
- Legacy -1 bedroom values normalised; 4BR+ units need a same-bedroom rent.
- Gross-yield plausibility cap and optional live URL verification of shortlisted listings.
- Market calibration to Dec 2026 Malaysia data.
- Tests, run metadata and data-age warnings.

### v2.1 — 2026-12-16

- Added `ChatGPT Verification Prompt` and `Estimated Monthly Net Worth Improvement (First 5 Years) — RM` columns.
- Added five-year net-worth engine with reducing-balance interest, tax, sinking fund, vacancy, repairs, acquisition/renovation amortisation and missing-data flags.
- Added automated prompt generation and tests; current output snapshot updated without re-scraping.

### v1.5 — 2026-05-20

- Live district discovery; initial rent cache/score pipeline.

### v1.0

- Initial sale + rent scraper, loan calculator and weighted scoring.
