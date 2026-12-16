# Rental Yield: December 2026 market calibration and bug-fix report

**Date:** 2026-12-16 (Asia/Kuala_Lumpur)  
**Scope:** Klang Valley residential (KL + Selangor), RM100k–RM1m sale listings  
**Sale data snapshot in this workspace:** 18–19 May 2026  
**Rent refresh:** 16 December 2026 (direct project searches)

This report records (a) the defects found in the original pipeline and how they were fixed, and (b) the Malaysian market data used to recalibrate the financial model.

---

## 1. Executive summary

The original outputs were not merely "a bit optimistic"; several were mathematically or structurally invalid:

1. Keyword searches were not filtering by location. PropertyGuru's `_freetextDisplay` label is not a search filter. A December test for "Sentul" returned **237,554 sale results nationally** instead of **1,733**; for rent, **146,883** instead of **1,802**.
2. The live district-discovery result was discarded, so every area used the broken keyword path. Only **47 of 147 unique areas** had sale data.
3. Rent listings were cached without validating transaction type, project identity or price plausibility. The old cache contained "monthly rents" of RM201,100, RM320,000 and RM1,000,000; the same RM1,000,000 listing was attached to three different projects.
4. "Net yield" divided cash flow **after loan repayment** by the **down payment**, producing a 63.79% "net yield" on a 16.44% gross-yield listing. It was a mislabelled leveraged cash-on-cash figure, not a net yield.
5. Site schema changes left build year, tenure and property type empty because the parser skipped nested feature arrays.
6. Seven area names exist in both KL and Selangor; they shared one resume-state key and one discovery key.
7. Rent data never expired; completed areas were never purged on a refresh; the sale delay parameter was not enforced on successful requests.

The pipeline has been rewritten around those issues. Listed rents were refreshed from current PropertyGuru results; the sale listing snapshot is still May 2026, so the rankings remain an analytical baseline until a full sale refresh is run.

---

## 2. Defects, evidence and fixes

### 2.1 Location filter did nothing (`_freetextDisplay` vs `freetext`)

**Observed 2026-12-16:**

| Query | Result count |
|---|---:|
| Sale, `_freetextDisplay=Sentul` only | 237,554 (districts across Malaysia, including Johor, Sabah, Penang) |
| Sale, `freetext=Sentul` | 1,733 (all first-page listings in Sentul) |
| Rent, `_freetextDisplay=Sentul` only | 146,883 |
| Rent, `freetext=Sentul` | 1,802 (mostly Sentul) |

The code also passed `_freetextDisplay` alongside district codes and project searches. Passing a district plus a keyword can cause PG to return the whole district instead of the keyword-filtered set.

**Fix:** central URL builder in `backend/pg_common.py`; keyword calls use `freetext=...`; district and keyword modes are mutually exclusive. `scraper.py` and `discover_districts.py` both use it.

### 2.2 District discovery ran but was thrown away

`run_scraper()` called `discover_all_districts(...)`, ignored the return value, and then called `load_district_cache()` which always returned `{}`. The sale scraper therefore always fell into keyword mode. Result: only areas that happened to have codes under the earlier code path produced data; the 100 remaining areas were effectively empty.

**Fix:** `discover_all_districts()` now returns state-qualified results and the orchestrator uses them. `--dry-run` prints them. The obsolete `district_cache.yaml` path is no longer read; obsolete cache-writing helper scripts were removed.

A corrected dry run on 16 December 2026 extracted 76 districts from 20 generic pages and mapped 59 of the 154 state-qualified entries to a live district code; the other 95 correctly fall back to keyword search. The old pipeline discarded this information.

### 2.3 Rent search was a district-wide scrape with a very loose join

For every project, the old code scraped up to five pages of **the whole district's rental results**, then matched titles with a rule that accepted any two shared words. That allowed:

- one listing to be assigned to multiple projects (the same RM1,000,000 record appeared under Ken Bangsar, Nadi Bangsar and Suasana Bangsar);
- a project to inherit unrelated buildings' rents;
- only the first five district pages to be searched, so real project listings deeper in the result set were missed;
- projects in keyword-only areas to trigger a nationwide rent search.

**Fix:** one direct project keyword request per project; conservative normalised title matching; type `RENT` required; one listing ID maps to the owner project; all rent records carry the query and timestamps.

### 2.4 Contaminated rent cache

The old `rent_cache.db` had 8,812 raw records and 2,258 cached medians. Examples:

- `Park Place`, 5BR median asking "rent" **RM35,000**, n=1
- `Park Regent @Desa Park City`, 3BR median **RM18,000**
- `Cube @ One South`, 3BR median **RM201,100**
- `Green Villa`, 4BR median **RM320,000**
- Three projects sharing listing 501354419 at **RM1,000,000** monthly

**Fix:** v2 schema with validation and per-bedroom outlier removal; legacy schema is backed up (`.v1-backup-<timestamp>.db`) and replaced. Rent bounds RM300–RM50,000/month, 100–10,000 sqft, RM0.20–50 psf; bedroom-group values outside 0.30×–3.00× the median are removed.

### 2.5 Net yield formula was wrong

Old code:

```
Net Yield = (Annual Rent - Annual Loan Repayment - Annual Operating Costs) / Down Payment
```

That deducts mortgage principal before the ratio, and divides by a down payment that excludes acquisition costs. It is neither a net yield nor a proper cash-on-cash return.

New:

```
Net yield  = NOI / purchase price
Cash-on-cash = annual cash flow after debt service / (down payment + acquisition costs)
```

The old top row ("Saujana Damansara", RM135,000, 3BR) displayed 16.44% gross and **63.79% net**. With the corrected definition, net yield is a normal single-digit operating yield and cash-on-cash is reported separately.

### 2.6 Acquisition costs and stress testing were missing

The old model only used a 10% down payment as cash invested. It ignored MOT, loan stamp duty, SPA/loan legal fees, valuation and SST. It also used one mortgage rate and did not test affordability.

**Fix:** standard Malaysian transaction-cost estimate, included in cash invested; base loan at 4.10%, stress at 5.10% (+100 bps), DSCR and stress DSCR.

### 2.7 Current PropertyGuru card schema was not parsed

PropertyGuru now puts bedrooms/bathrooms in nested arrays and property type/tenure/build year in `listing-card-v2-*` feature objects. The old parser loop skipped any feature that was a list and therefore lost:

- bedrooms/bathrooms from features
- property type (`Service Residence`, etc.)
- tenure
- build year

**Fix:** recursive feature flattener and feature-ID parser; direct listing fields remain primary; badges are a build-year fallback; sale/rent type codes are checked.

### 2.8 Cross-state name collision

`Ampang`, `Batu Caves`, `Cheras`, `Gombak`, `Kepong`, `Sentul`, `Ulu Kelang` each appear in both `Kuala_Lumpur` and `Selangor` in `cities.json`. `scrape_state` and district discovery were keyed by area name only, so one state could skip the other's scrape. The resume table also had no state column.

**Fix:** state-qualified keys (`state::area`), migrated `scrape_state` with new primary key `(state, area_name, listing_type)`, and duplicate state-specific MRT overrides.

### 2.9 Missing comparables were treated as perfect/neutral incorrectly

- Rent: if a 3BR had no 3BR rent, the old code used the project-wide median across all bedroom types. That is systematically wrong for larger units. Fixed with exact-bedroom median → rent-psf × area fallback → no estimate. Project median is only used when the sale bedroom count is unknown.
- Price: the subject listing was included in its own project median. Fixed by excluding it and prefer same-bedroom comparables.
- Building quality: a missing build year was forced to 2008 (worst score). Fixed to neutral.
- Scoring weights: missing keys silently fell back to individual defaults and weights were not checked. Fixed with strict validation.
- Rent scores: any one-listing estimate was allowed into the top shortlist. Fixed with confidence tiers; shortlist defaults to medium or better.

### 2.10 Staleness and operational bugs

- Rent cache was permanent. Now TTL 31 days and `--refresh-rent`.
- Sale page delay was not applied after successful requests. Now applied.
- `--area` did not make it clear that rents are still refreshed globally; documented.
- `discover_districts.py` used `Path` in `__main__` without importing it; fixed.
- A missing/exhausted legacy cache is no longer reused.
- CSV output now flags data confidence, source timestamps and missing-rent rows.

### 2.11 Snapshot age, dead links and implausible high-yield tops

The inherited sale database was 210 days old at the time of this report. When the top-ranked eligible candidates were checked against their live listing pages on 16 December 2026:

- **223 candidates checked**
- **197 were already inactive** (redirected to a project/search page or otherwise no longer a listing)
- **6 were still live but had a changed asking price**
- **20 were active at the same asking price**, which filled the verified shortlist

The previous shortlist would have led with listings such as TRX Residences 5-bedroom units around RM550,000–RM600,000 and 1,650 sq ft, computed at 26%–28% net yield because the rent lookup fell back to project-wide rent psf × area. That project's rental data had no 5-bedroom comp; the sale stack was also inconsistent with the rest of the project. Similar extreme cases included 4-bedroom TRX units at under RM700k and 53%+ gross-yield rows.

Three safeguards were added:

1. **No psf fallback for 4BR+ units.** A missing bedroom count must use an actual same-bedroom rent or stay unscored.
2. **Gross-yield plausibility cap.** Listings above 15% gross yield remain in `all_sales_listings.csv` with a note but are excluded from the default shortlist for manual verification.
3. **Optional live URL verification** (`--verify-shortlist`) checks that a candidate still exists at the same asking price. Only those active listings are published in `top_shortlist.csv`. The current 20 are all `active`; the 197 inactive and 6 repriced candidates are marked in `all_sales_listings.csv`.

This addresses visible false positives, but it does not replace a full current sale scrape: the verified candidates still come from the old universe, and new listings are missing.

---

## 3. Latest Malaysian market data used for calibration

### 3.1 Rates

| Item | Latest reading | Treatment |
|---|---|---|
| Overnight Policy Rate (OPR) | **2.75%**, unchanged at BNM's final 2026 MPC (6 Nov 2026); BNM data as of 11 Dec 2026 | Context; no direct formula |
| 3-month KLIBOR | **3.75%** (11 Dec 2026) | Context for funding cost |
| Effective home-loan rates | Commonly around 3.8%–5.6%; BSN publishes a 4.10% (SBR + 1.35%) example; campaign rates around 3.60% exist for eligible buyers | Use **4.10%** base, **5.10%** stress |
| SBR | 2.75% | Pricing benchmark for SBR-linked loans |

Sources: [BNM interest-rate data](https://data.bnm.gov.my/nsdp/interest-rates), [The Star, 6 Nov 2026](https://www.thestar.com.my/business/business-news/2026/11/06/bnm-keeps-interest-rates-unchanged), [BSN rates](https://www.bsn.com.my/page/interest-rates), [Raine & Horne rate range](https://raineandhorne.com.my/housing-loan-rates-malaysia/).

### 3.2 Rental yields and rents

The Edge/Savills Klang Valley Residential Property Monitor 2Q2026:

- Klang Valley high-rise **gross rental yields ~3–5%**; after costs, net yields often **1.5–3%** ([The Edge, "Know Your Stuff: Buy-to-let", Feb 2026](https://dev.theedgemalaysia.com/node/792631)).
- KLCC 2BR average price ~RM1.51m; Bangsar ~RM1.03m; Mont Kiara ~RM860k. Rents rose **7.1%** (KLCC), **6.3%** (Bangsar), **8.4%** (Mont Kiara) year on year ([Savills 2Q2026](https://dev.theedgemalaysia.com/node/816791)).
- Selangor high-rise: Bandar Sunway ~RM920k / RM3,800 rent / **~5%** gross yield; Subang Jaya ~RM800k / RM3,200 / **4.8%**; Shah Alam ~RM800k / RM2,900 / **4.4%**; Petaling Jaya ~RM1.11m / RM3,750 / **4.1%**.
- Landed terraced yields in the same report ranged roughly **2.3–3.2%** in selected Klang Valley areas.

Model changes:

- Net-yield "perfect" score threshold lowered from **6.0% to 3.0%**.
- Rent asking-to-achieved haircut of **5%**.
- Rent score benchmark is 20 retrieved project rent listings, the default one-page sample cap; it is a liquidity proxy, not occupancy.
- Building quality is explicitly an age proxy.
- Acquisition costs modelled separately so "net yield" is no longer used as a cash-on-cash substitute.

### 3.3 Rail and accessibility

The **LRT3 Shah Alam line opened on 29 June 2026**, per Savills/StarProperty's 2Q2026 reporting. Area connectivity proxies were reviewed for the operating network, including Bandar Utama, Kayu Ara, Glenmarie, Shah Alam, Klang and suburban Selangor. Scores are 0–10 area-level proxies, not walking distances, and state-specific overrides handle duplicate area names.

Sources: [Savills 2Q2026](https://dev.theedgemalaysia.com/node/816791), [StarProperty 2Q2026 wrap, 20 Nov 2026](https://www.starproperty.my/news/property-news/selective-buyers-drive-resilience-in-klang-valley-s-secondary-market/137585).

### 3.4 Transaction costs and policy

- Standard MOT duty: 1% first RM100k, 2% next RM400k, 3% next RM500k, 4% above RM1m.
- Loan stamp duty: 0.5% of loan.
- SRO 2023 legal-fee scale: 1.25% first RM500k + 1% after, minimum RM500; 8% SST; discounts up to 25% are permitted but not assumed.
- Valuation fee assumed RM1,000.
- Budget 2026 extended first-home stamp-duty relief terms (subject to eligibility) but this model does **not** assume any first-home exemption.
- From 1 Jan 2026, a flat **8%** transfer duty applies to residential purchases by foreign individuals/companies who are not citizens/PRs. Not relevant to a standard Malaysian-citizen scenario.
- Rental income is taxed separately from property gains. Resident individuals generally pay progressive rates; non-residents are generally taxed at 30% (subject to specific rules and allowable deductions). This model deliberately excludes income tax, RPGT and exit costs; those are investor-specific and belong in the final spreadsheet.

Sources: [HousingWatch cost guide](https://www.housingwatch.my/property/cost-buying-property-malaysia/), [EdgeProp hidden costs](https://www.edgeprop.my/guides/buying/8-hidden-costs-of-buying-a-house-in-malaysia-beyond-the-down-payment), [Savills 2026 rulebook](https://www.savills.com.my/blog/article/239841/singapore-articles/the-2026-malaysia-property-rulebook--taxes--mm2h-and-the-8--stamp-duty.aspx), [RSM Budget 2026 highlights](https://www.rsm.global/malaysia/sites/default/files/media/05%20Tax/Newsletter/PDF/Budget%202026%20Highlights.pdf), [IQI rental-income tax guide](https://iqiglobal.com/blog/posts/market-insights/rental-income-tax-guide-malaysia/), [PwC individual tax summary](https://taxsummaries.pwc.com/Malaysia/Individual/Taxes-on-personal-income).

### 3.5 Maintenance and operating assumptions

Actual JMB/MC fees are property-specific and often missing from cards. The model uses conservative configurable tiers:

- Service Residence: RM0.40 psf/month
- Condominium: RM0.35 psf/month
- Apartment: RM0.25 psf/month
- Flat: RM0.15 psf/month

Recent reporting cited **RM0.75 psf/month** for a luxury condo example; older or smaller buildings can be much lower. Treat the tier as a placeholder and replace it with the actual maintenance rate from the SPA/JMB statement for any shortlisted unit.

Sources: [EdgeProp, 16 Dec 2026 luxury-maintenance example](https://www.edgeprop.my/content/1918782/kl-luxury-condos-could-cut-operating-costs-rm2050-unit-annually-says-jiqi).

---

## 4. What "net yield" means now

For a RM600,000 unit financed with 10% down, 4.10% over 35 years, 900 sqft, RM2,800 rent, 5% rent haircut, RM0.40 psf maintenance, 5% repairs, one month/year vacancy, RM150/month tax/insurance:

- Estimated rent: RM2,660/month
- Operating costs: ~RM840/month
- NOI: ~RM1,820/month → **~3.6% net yield**
- After mortgage: cash flow is materially lower
- Cash invested: down payment + roughly RM30,700 transaction costs → cash-on-cash is separate
- Stress case: +100 bps

The exact result changes with every assumption; see `output/all_sales_listings.csv` and `output/run_metadata.json` for the latest run.

---

## 5. Data-quality caveats for the checked-in outputs

1. **Sale prices are a May 2026 snapshot.** The current rent refresh is December 2026. Before acting, run:

   ```bash
   cd backend
   python scraper.py
   ```

   A full run (without `--resume`) re-scrapes completed areas and purges stale
   listings for each area after that area completes. `--resume` only fills gaps
   and resumes unfinished work; it deliberately skips completed areas.
2. **Asking prices and asking rents are not transacted prices and signed rents.** Use Brickz/EdgeProp/JPPH and actual tenancy evidence.
3. **Rent sample sizes can be small.** `rent_confidence`, `rent_basis` and `rent_sample_count` are output for each row; the shortlist excludes low-confidence estimates by default.
4. **Marketing-title cards** are excluded from scoring and listed separately in `unscored_sales_listings.csv`. These were promoted "RM260K, 14% ROI" style cards whose title is not a building name.
5. **Income tax, RPGT, renovation, furnishing and management quality are not included.** Do not treat the score as a final investment decision.
6. **Connectivity is a manual area-level proxy.** Do not confuse it with a measured walking distance.
7. **HTTP 200 is not proof of a live listing.** The old top entry for The Sentral Residences now redirects to a generic project page. `--verify-shortlist` detects this; the current top 20 were checked on 16 December 2026. Rows not checked retain blank `listing_status`.
8. **Two different numbers exist for "yield".** The screener's `net_yield_pct` is an unlevered NOI / price metric; `cash_on_cash_return_pct` is the levered cash-return metric. Do not compare them interchangeably.

---

## 6. Reproduction

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cd backend

# current live rent refresh with existing sale snapshot
python scraper.py --skip-sale --refresh-rent

# no network, recompute with changed assumptions
python scraper.py --rescore-only

# no network re-score + live shortlist URL checks
python scraper.py --rescore-only --verify-shortlist

# tests
cd ..
python -m unittest discover -s backend/tests -v
```

Configuration and citations are in `backend/config.yaml`. Per-row scrape dates and confidence are in the CSV outputs. Run-level data ages and warnings are in `output/run_metadata.json`.

---

## 7. Result of this run (16 December 2026)

| Measure | Count |
|---|---:|
| Sale rows in DB | 26,900 |
| Unique sale listings after de-duplication | 19,260 |
| Scored (rent joined) | 17,443 |
| Unscored | 1,817 |
| Clean rent listings / projects with rent | 12,944 / 958 |
| Passed rent-confidence and yield filters | 15,201 |
| Top candidates live-checked | 223 |
| Inactive at check | 197 |
| Price changed | 6 |
| Active at unchanged price (published shortlist) | 20 |
| State-qualified areas with sale data | 47 of 154 |

Top 10 of the 20 live-verified results:

| # | Project | Price | Est. rent | Net cash flow | Net yield |
|---:|---|---:|---:|---:|---:|
| 1 | Star Residences Two | RM450,000 | RM4,750 | +RM1,887 | 9.88% |
| 2 | Pavilion Ceylon Hill | RM800,000 | RM6,888 | +RM2,188 | 8.13% |
| 3 | Sunway Flora Residences | RM600,000 | RM4,180 | +RM559 | 5.97% |
| 4 | The Face Suites (Platinum Suites) | RM550,000 | RM4,322 | +RM1,054 | 7.15% |
| 5 | The Face Suites (Platinum Suites) | RM500,000 | RM4,322 | +RM1,214 | 7.76% |
| 6 | Paisley @ Tropicana Metropark | RM600,000 | RM4,750 | +RM1,178 | 7.20% |
| 7 | Idaman Residence | RM1,000,000 | RM6,175 | +RM620 | 5.59% |
| 8 | The Face Suites (Platinum Suites) | RM588,000 | RM4,322 | +RM898 | 6.68% |
| 9 | Sky Condominium (Skyz Residences) | RM400,000 | RM3,159 | +RM634 | 6.75% |
| 10 | Paisley @ Tropicana Metropark | RM600,000 | RM4,750 | +RM1,143 | 7.13% |

The rents are current asking-rent medians less a 5% haircut. Sale sides remain from May 2026. These are candidates for verification, not confirmed bargains.

---

## 8. Added analysis columns (16 December 2026, no re-scrape)

The existing scored snapshot was enriched in place without re-fetching sale or rent listings. Future runs generate the same columns from `backend/analysis_columns.py`:

1. **ChatGPT Verification Prompt** — one copy-ready prompt per property row. It gives the model the listing facts, price/rent/psf, rent confidence, yields, cash-on-cash ROI, DSCR/stress result, financing and tax assumptions, five-year net-worth calculation and live-check status, then asks it to verify reality/availability, reject lelong/fake/clickbait listings, recalculate the numbers and return a PROCEED/STOP verdict with sources.
2. **Estimated Monthly Net Worth Improvement (First 5 Years) — RM** — average monthly net-worth change over months 1–60:

   `rent − reducing-balance loan interest − operating costs − rental income tax − (acquisition + renovation)/60`

   Operating costs include maintenance, sinking fund (10% of maintenance), vacancy, repairs, assessment tax, quit rent, insurance and management/tenant placement. Loan principal and down payment are not expensed. Capital appreciation is 0%. Tax uses a configurable 25% owner marginal rate on positive taxable rental income after eligible deductions; vacancy is not a tax deduction. Renovation is an assumed RM30 psf. Missing or implausible inputs are written as `MISSING — <reason>`.

Validation of this snapshot:

- 17,421 of 17,443 scored rows have a numeric net-worth figure; 22 have `MISSING` flags for implausible built-up area or price psf (including rows with 250,000–800,000 sq ft and RM0.77–RM1.00 psf-type data errors).
- All 1,817 unscored rows have `MISSING` flags.
- Top 20 rows all have numeric values (−RM558 to +RM1,485/month) and remain live-verified.
- Examples of top-20 negative monthly net-worth improvement despite positive cash flow: Idaman Residence (−RM558) and Sunway Flora Residences (−RM436), reflecting the five-year tax/capex/renovation treatment that the headline cash-flow column excludes.

Tax-deduction treatment was checked against current Malaysian landlord guidance: loan interest, assessment/quit rent, insurance, maintenance, sinking fund, repairs and management costs are deductible; principal, capital renovation and a vacancy allowance are not deducted (see [Maybank rental-property tax notes](https://www.maybank2u.com.my/maybank2u/malaysia/en/articles/properties/insurance-and-taxes/rental-property-tax.page), [IQI rental-income tax guide](https://iqiglobal.com/blog/posts/market-insights/rental-income-tax-guide-malaysia/)).
