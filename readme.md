# Rental Yield — PropertyGuru Malaysia scraper and shortlist engine

A data-driven shortlisting tool for residential property investors in Kuala Lumpur and Selangor. It collects sale and rent listings from PropertyGuru Malaysia, estimates conservative rental income from comparable units, calculates cash flow, net yield, cash-on-cash return and stress-tested debt service, then ranks candidates so a human can verify the final few.

This is a **screening tool**, not a valuation or financial-advice tool. Asking rents and asking prices are not the same as signed tenancies and transacted values. Always verify a shortlisted unit against the actual SPA, maintenance statements, tenancy agreement and a site visit.

> **December 2026 data note.** The checked-in sale snapshot is from 18–19 May 2026; rents were refreshed directly from PropertyGuru on 16 December 2026 for all projects that could be matched. A live verification pass then checked the top-ranked candidates: **223 were checked, 197 were already redirected/removed, 6 had a changed price and 20 live, unchanged-price listings were retained**. Only 47 of 154 state-qualified area entries had sale data in the inherited snapshot, so this shortlist is a live-checked subset of the old universe, not a complete current market census. Each row carries `sale_scraped_at`, `rent_scraped_at`, `listing_status` and `listing_verified_at`; `run_metadata.json` reports this and the sale snapshot age. Run a full scrape before making an offer.

## Latest changes (December 2026)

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
- Rent-psf fallback is disabled for 4BR+ units, gross yields above 15% are flagged for manual verification and kept out of the default shortlist, and `--verify-shortlist` checks candidate URLs against current PropertyGuru listing pages. In the December pass, 197 of 223 checked top candidates were already redirecting to project pages and 6 had repriced; live verification prevents publishing those dead links.

## Quick start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cd backend
python scraper.py --dry-run     # discover codes and preview, no scraping
python scraper.py --verify-shortlist   # full scrape + rent refresh + score + live check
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

# Recompute and live-check candidates; only active, unchanged-price listings
# are retained in top_shortlist.csv
python scraper.py --rescore-only --verify-shortlist

# Resume/pick up incomplete areas without restarting completed ones
python scraper.py --resume

# Retry one area (partial-name match) and refresh its stale rents
python scraper.py --area "Bangsar"

# Route through a proxy
python scraper.py --proxy http://127.0.0.1:8080

# Tests
cd ..
python -m unittest discover -s backend/tests -v
```

Run commands from the project root or from `backend/`; the scripts resolve the project root from their own file location.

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
              join project + bedroom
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
        top_shortlist.csv          (live-verified active, top N)
        all_rentals_listings.csv   (raw clean rent listings for traceback)
        area_progress.csv          (154 state-qualified areas, codes, counts)
        run_metadata.json          (data dates, assumptions, warnings)
```

### Collection details

- **Sale pages:** district code when available, otherwise `freetext=<area>`; property types APT/CONDO/FLAT/SRES; RM100k–1m; built from 2009 onward (year filters roll forward with the current year).
- **Rent pages:** direct `freetext=<project>` search, then strict project-name matching. We no longer re-scrape an entire district's rent pages once per project.
- **Freshness:** sale state is resumed with `--resume`; completed areas are skipped. Rent projects are refreshed after `scraper.rent_cache_ttl_days` (default 31).
- **De-duplication:** listing ID → URL → project+price+bedrooms+floor-area fingerprint. Checks happen before project statistics and scoring, so duplicates do not inflate competition counts or medians.
- **Quality filters:** price/area/rent/region bounds, sale-vs-rent type codes, bedroom-group rent outlier removal, marketing-title detection. Unscored listings are retained in a separate CSV for audit.

## Current snapshot (16 December 2026)

- 26,900 sale rows in the database → 19,260 after deduplication → **17,443 scored**, 1,817 unscored. Most unscored rows are "no comparable project rent" (1,593), marketing-title cards (216) or missing price/area (8).
- **12,944 clean rent listings across 958 projects**; 15,201 listings passed the confidence and gross-yield filters before live verification.
- Top-candidate live verification: **223 checked, 197 inactive, 6 repriced, 20 active at the same price**. Only the 20 active listings are in `top_shortlist.csv`.
- Sale snapshot: 210 days old and only 47/154 state-qualified area entries covered. This is the one big remaining limitation of the current run.
- The two analysis columns were added to this existing snapshot without re-scraping sale or rent data. Invalid inputs are flagged rather than filled.

Top 10 of 20 live-verified active listings (asking prices, current asking-rent medians, 5% rent haircut):

| # | Project | Price | Est. rent | Net cash flow | Net yield | 5-yr net worth / mo |
|---:|---|---:|---:|---:|---:|---:|
| 1 | Star Residences Two | RM450,000 | RM4,750 | +RM1,887 | 9.88% | +RM906 |
| 2 | Pavilion Ceylon Hill | RM800,000 | RM6,888 | +RM2,188 | 8.13% | +RM913 |
| 3 | Sunway Flora Residences | RM600,000 | RM4,180 | +RM559 | 5.97% | -RM436 |
| 4 | The Face Suites (Platinum Suites) | RM550,000 | RM4,322 | +RM1,054 | 7.15% | +RM250 |
| 5 | The Face Suites (Platinum Suites) | RM500,000 | RM4,322 | +RM1,214 | 7.76% | +RM322 |
| 6 | Paisley @ Tropicana Metropark | RM600,000 | RM4,750 | +RM1,178 | 7.20% | +RM204 |
| 7 | Idaman Residence | RM1,000,000 | RM6,175 | +RM620 | 5.59% | -RM558 |
| 8 | The Face Suites (Platinum Suites) | RM588,000 | RM4,322 | +RM898 | 6.68% | +RM125 |
| 9 | Sky Condominium (Skyz Residences) | RM400,000 | RM3,159 | +RM634 | 6.75% | -RM113 |
| 10 | Paisley @ Tropicana Metropark | RM600,000 | RM4,750 | +RM1,143 | 7.13% | +RM197 |

These are high-yield candidates, not confirmed bargains. The scores compare listings mostly within the old 47-area sale universe; they cannot see current listings in the other 107 area entries or new launches. Verify agent reputation, tenancy, maintenance, valuation and transaction evidence before making an offer.

## Financial definitions

All loan rates and cost percentages are annual unless noted.

```
Gross yield      = annual estimated rent / purchase price
Net yield        = net operating income / purchase price
Cash-on-cash     = annual net cash flow after debt service / cash invested
Net cash flow    = monthly rent - operating costs - monthly loan instalment
Net operating income (NOI)
                 = monthly rent - maintenance - repairs - vacancy -
                   property tax/insurance - management/agent fee
Cash invested    = down payment + transfer duty + loan stamp duty +
                   SPA/loan legal fees + valuation
DSCR             = monthly NOI / monthly loan instalment
```

Acquisition costs use standard Malaysian tiers: MOT 1% on the first RM100k, 2% on the next RM400k, 3% on the next RM500k, 4% above RM1m; loan stamp duty 0.5%; SRO-scale legal fees of 1.25% on the first RM500k and 1% thereafter (minimum RM500 per instrument), plus 8% SST; RM1,000 valuation estimate. First-home stamp-duty exemptions are **not** assumed.

The core yield/cash-flow columns deliberately exclude investor-specific rental income tax, RPGT/capital-gains tax, renovation, furnishing and tenant-default costs. Rental income tax and an assumed renovation allowance are modelled only in the separate five-year net-worth column described below. Taxable rental income depends on residency and total income; set the owner marginal rate in `config.yaml` for your circumstances.

## Five-year net-worth column

The second analysis column is the **average monthly net-worth improvement over months 1–60**, in ringgit:

```
Monthly net worth = rent
                  - reducing-balance loan interest
                  - operating costs (maintenance + sinking fund + vacancy +
                    repairs + assessment tax + quit rent + insurance +
                    management/tenant placement)
                  - rental income tax
                  - (acquisition costs + assumed renovation) / 60
```

It deliberately does **not** subtract loan principal or the down payment: those convert cash into equity. Zero capital appreciation is assumed. The result allows negative values.

Assumptions in `config.yaml` (`net_worth_5y`):

- owner marginal rental-income tax: **25%** on positive taxable rental income after loan interest and eligible operating deductions. Vacancy is an economic buffer and is not tax-deductible; rental losses are ring-fenced at zero tax. Non-resident owners can switch to 30%;
- sinking fund: **10%** of maintenance;
- renovation/furnishing allowance: **RM30 psf**, spread with all acquisition costs over 60 months;
- assessment tax, quit rent and insurance: the existing RM150/month combined cost in `costs.tax_insurance_monthly`;
- loan: existing reducing-balance rate, tenure and LTV; 0% appreciation.

`all_sales_listings.csv` has **17,421 numeric values** and **22 `MISSING — ...` flags** for implausible area/psf inputs; `unscored_sales_listings.csv` flags all **1,817** unscored rows rather than inventing rent or net worth. Top 20 rows are numeric.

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

Only `top_shortlist.csv` applies the minimum rent-confidence filter (default: medium, so one-comparable estimates are excluded). It also excludes listings whose gross yield exceeds the 15% plausibility cap (flagged in `data_notes` for manual checking). `all_sales_listings.csv` keeps low-confidence and high-yield outliers with their flags so they remain auditable.

## Outputs

| File | Description |
|---|---|
| `output/all_sales_listings.csv` | Scored sale listings with conservative rent, full cost/yield/cash-flow/stress metrics, scoring components, data-confidence notes, the ChatGPT verification prompt and five-year net-worth column |
| `output/unscored_sales_listings.csv` | Listings without a clean comparable rent and marketing-title cards, with the reason, a verification prompt and an explicit `MISSING` net-worth flag |
| `output/top_shortlist.csv` | Top live-verified active listings (default 20) by weighted score when `--verify-shortlist` is used, with both new columns |
| `output/all_rentals_listings.csv` | Clean rent-listing trace, including project, rent, bedrooms, area, district, URL and scrape date |
| `output/area_progress.csv` | All 154 state-qualified city entries with district code, listing count, page progress and completion |
| `output/run_metadata.json` | Generation time, data-age ranges/warnings, config assumptions and market-data links |

Key CSV columns include `monthly_rent` (after the haircut), `rent_asking`, `rent_basis`, `rent_confidence`, `rent_sample_count`, `gross_yield_pct`, `net_yield_pct`, `cash_on_cash_return_pct`, `dscr`, `stress_net_monthly_cash_flow`, `total_acquisition_costs`, `cash_invested`, date stamps and `data_notes`.

With `--verify-shortlist`, checked rows also carry `listing_status` (`active`, `inactive`, `price_changed`, `check_failed`), `live_price` and `listing_verified_at`. Only `active` listings at an unchanged price are published in `top_shortlist.csv`. Blank verification fields mean the row was never checked (the check only walks down the ranked candidate list until it fills 20).

## Configuration

`backend/config.yaml` controls:

- sale price/year filters, request delays and retry limits, keyword page cap;
- rent cache TTL, direct-search page cap, rent sample thresholds;
- loan rate, stress rate, down payment, tenure;
- maintenance fee tiers, repairs, vacancy, tax/insurance, management and tenant-placement costs;
- acquisition-cost assumptions and SST;
- five-year net-worth owner tax rate, sinking-fund share, renovation allowance and analysis window;
- rent haircut and shortlist confidence/size;
- gross-yield plausibility cap and live-shortlist verification limits;
- scoring weights, thresholds and area connectivity proxies;
- market reference values and source links shown in `run_metadata.json`.

Invalid weights fail fast. `config.yaml` is the single source of truth; no code changes are needed to tune assumptions.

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
│   └── MARKET_DATA_2026-12.md
├── backend/
│   ├── scraper.py              # orchestrator, metrics, CSV outputs
│   ├── pg_common.py            # URL, Next.js JSON, feature and name helpers
│   ├── discover_districts.py   # live district-code discovery
│   ├── rent_proxy.py           # rent search, validation, cache and lookup
│   ├── loan.py                 # amortisation, acquisition costs, cash flow
│   ├── net_worth.py            # 5-year reducing-balance net-worth engine
│   ├── analysis_columns.py     # AI verification prompt + net-worth output columns
│   ├── score.py                # 7-component scoring engine
│   ├── config.yaml
│   ├── cities.json
│   ├── COMMANDS.txt
│   ├── discover_all_codes.py   # bulk discovery helper
│   └── tests/                  # unittest suite
├── output/                     # generated results
├── scrape_state.db             # state + sale listings
└── rent_cache.db               # clean rent listings + cache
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
