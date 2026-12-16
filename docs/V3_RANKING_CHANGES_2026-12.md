# RentalYield v3.0 — before/after ranking report

> **Historical report.** v3.1 supersedes these rankings with explicit
> evidence qualification. The checked-in v3.1 offline rescore produces an
> empty ranked shortlist because the legacy rent/sale provenance is
> insufficient. See [V3_1_REMEDIATION_REPORT.md](V3_1_REMEDIATION_REPORT.md).

**Run:** 16 December 2026, rescore-only + selective verification  
**Snapshots:** sale data 18–19 May 2026; rent data 16 December 2026  
**History months available:** 1 (all project ranks are provisional)  
**Scope:** 47 of 154 state-qualified area entries have sale data in the inherited database.

## What changed

- The legacy seven-component `total_score` is preserved for comparison.
- v3 ranks by `adjusted_score = revised_investment_score × credibility_score / 100`.
- The v3 score weights five-year net worth 30%, net cash flow 20%, net yield 15%, cash-on-cash 10%, rental evidence 10%, stress resilience 10%, connectivity/age 5%.
- Default shortlist requires no hard credibility flag, medium-or-better rent confidence, positive five-year net worth, active detail-page status and gross yield at or below the 15% market guard.
- Stage 2 inspected 379 promising/suspicious detail pages: 44 active, 335 redirected/removed. Stage 3 reviewed 20 ambiguous candidates (cached after the first paid pass). One was AI-flagged as materially misrepresented: the old #1 **Star Residences Two** at RM450,000.

## Old v2.1 top 20: where each went

| v2 rank | Listing | v2 project | Outcome in v3 |
|---:|---|---|---|
| 1 | 42878945 | Star Residences Two | Excluded: AI `MISREPRESENTED`; ROI/guaranteed-occupancy/cashback claims and 40%+ comparable-price gap. Credibility 80, MEDIUM risk. |
| 2 | 501073155 | Pavilion Ceylon Hill | Retained, v3 #3 |
| 3 | 501299666 | Sunway Flora Residences | Excluded: five-year net worth −RM436/month |
| 4 | 42901412 | The Face Suites (Platinum Suites) | Retained, v3 #14 |
| 5 | 42879120 | The Face Suites (Platinum Suites) | Excluded: credibility 50, HIGH risk; not in active detail set |
| 6 | 501340519 | Paisley @ Tropicana Metropark | Retained, v3 #13 |
| 7 | 60273336 | Idaman Residence | Excluded: five-year net worth −RM558/month |
| 8 | 42160428 | The Face Suites (Platinum Suites) | Not retained: lower v3 adjusted score/live status; old rank was total_score-only |
| 9 | 500736466 | Sky Condominium | Excluded: five-year net worth −RM113/month |
| 10 | 38787622 | Paisley @ Tropicana Metropark | Retained, v3 #15 |
| 11 | 500110440 | Picasso Residence | Retained, v3 #1 |
| 12 | 37892194 | Residensi Solaris Parq | Excluded: five-year net worth −RM145/month |
| 13 | 501178054 | Trion 2 @ KL | Excluded: credibility 50, HIGH risk |
| 14 | 500201718 | Tropicana Gardens | Retained, v3 #12 |
| 15 | 43151058 | Banyan Tree Signatures | Retained, v3 #11 |
| 16 | 43371204 | Sunway Geo Residence | Retained, v3 #9 |
| 17 | 43117919 | Sky Suites @ KLCC | Excluded: credibility 65, HIGH risk |
| 18 | 39951354 | Paisley @ Tropicana Metropark | Excluded: five-year net worth −RM10/month |
| 19 | 60035619 | Sapphire Paradigm | Excluded: five-year net worth −RM275/month |
| 20 | 501195567 | Verando Residence | Excluded: credibility 30, CRITICAL risk |

**Result:** 8 of the old 20 remain in the 15-row default shortlist. Several old top-10 names were dropped for negative five-year net worth, a hard/credibility risk, or because the old total_score rewarded a very low asking price that v3 treats as a price anomaly.

## New v3 default shortlist (15 qualified)

| # | Listing | Project | Price | Estimated rent | Net cash flow | Net yield | 5-yr net worth / mo | Cred. | Adj. | Status |
|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | 500110440 | Picasso Residence | RM775,000 | RM6,650 | +RM2,129 | 8.14% | +RM873 | 95 | 94.11 | live page only |
| 2 | 60233566 | The Tropika | RM500,000 | RM5,699 | +RM2,490 | 10.82% | +RM1,360 | 95 | 94.11 | live page only |
| 3 | 501073155 | Pavilion Ceylon Hill | RM800,000 | RM6,888 | +RM2,188 | 8.13% | +RM913 | 95 | 93.33 | live page only |
| 4 | 501080141 | Megah Rise | RM600,000 | RM7,125 | +RM3,122 | 11.09% | +RM1,526 | 95 | 93.15 | live page only |
| 5 | 500414278 | Isola | RM810,000 | RM7,600 | +RM2,756 | 8.93% | +RM1,311 | 95 | 92.70 | live page only |
| 6 | 500234899 | Nadayu28 | RM900,000 | RM10,047 | +RM4,576 | 10.95% | +RM2,636 | 95 | 91.84 | live page only |
| 7 | 41832311 | One Cochrane Residence | RM450,000 | RM3,800 | +RM1,091 | 7.76% | +RM371 | 95 | 86.47 | live page only |
| 8 | 60256960 | The Tropika | RM630,000 | RM5,699 | +RM1,718 | 8.12% | +RM436 | 90 | 85.70 | live page only |
| 9 | 43371204 | Sunway Geo Residence | RM350,000 | RM3,219 | +RM987 | 8.23% | +RM344 | 95 | 83.16 | live page only |
| 10 | 60096175 | Idaman Residence | RM860,000 | RM6,175 | +RM1,352 | 6.73% | +RM258 | 95 | 79.29 | live page only |
| 11 | 43151058 | Banyan Tree Signatures | RM500,000 | RM6,175 | +RM2,818 | 11.61% | +RM1,485 | 80 | 79.02 | manual review |
| 12 | 500201718 | Tropicana Gardens | RM680,000 | RM5,510 | +RM1,399 | 7.32% | +RM258 | 95 | 77.86 | live page only |
| 13 | 501340519 | Paisley @ Tropicana Metropark | RM600,000 | RM4,750 | +RM1,178 | 7.20% | +RM204 | 95 | 76.36 | live page only |
| 14 | 42901412 | The Face Suites (Platinum Suites) | RM550,000 | RM4,322 | +RM1,054 | 7.15% | +RM250 | 85 | 69.94 | live page only |
| 15 | 38787622 | Paisley @ Tropicana Metropark | RM600,000 | RM4,750 | +RM1,143 | 7.13% | +RM197 | 80 | 63.96 | live page only |

No listing passed the full set of v3 defaults beyond these 15; the 20-row cap was not filled with rejected candidates. The remaining 2,884 suspicious rows are in `suspicious_listings.csv`.

## Project ranking caveat

The current project ranking has **637** projects that meet the explicit 5-sale-unit and 5-rental-comparable thresholds, but only one completed monthly snapshot. Every rank is therefore `PROVISIONAL` and `Historical Consistency Score` is blank. Top current-snapshot projects by the configured project formula are:

| # | Project | Units | Median 5-yr NW/mo | Median gross yield | Project credibility | Suspicious rate | Project score |
|---:|---|---:|---:|---:|---:|---:|---:|
| 1 | Sunway Geo Residence | 5 | 1,551 | 18.52% | 70 | 50.0% | 96.47 |
| 2 | TRX Residences | 5 | 23,692 | 85.50% | 70 | 41.7% | 93.18 |
| 3 | Bangsar Trade Centre (Pantai Plaza) | 6 | 2,682 | 21.97% | 70 | 14.3% | 87.88 |
| 4 | Empire Subang | 5 | 115 | 9.68% | 90 | 0.0% | 63.41 |
| 5 | Suasana Lumayan | 32 | −329 | 9.12% | 90 | 3.0% | 62.47 |

Those top project rows are dominated by very high rental yields and have a credibility score of 70 and a 50% suspicious-listing rate. This is exactly why the project sheet carries those columns and why no project may be presented as historically proven until three independent months exist. The individual default shortlist is the more defensible output in this run; the project ranking is a provisional diagnostic, not an investment recommendation.

## Reproduce

```bash
cd /Users/KAHWLEE/PProjects/RentalYield
REQUESTS_CA_BUNDLE=/opt/homebrew/etc/openssl@4/cert.pem \
  .venv/bin/python backend/scraper.py --rescore-only --verify-shortlist
.venv/bin/python -m unittest discover -s backend/tests -v
```

The explicit CA bundle is only needed on a TLS-intercepting network; alternatively set `REQUESTS_CA_BUNDLE`/`SSL_CERT_FILE` or `verification.ai.ca_bundle`. Never disable TLS verification. DeepSeek is used only when `DEEPSEEK_API_KEY` is present; results are cached by detail content hash and reused.
