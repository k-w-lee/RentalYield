import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import analysis_columns as ac  # noqa: E402
import scraper  # noqa: E402


def sample_row():
    return {
        "listing_id": 42878945,
        "url": "https://www.propertyguru.com.my/property-listing/star-residences-two-for-sale-by-kevin-ooi-42878945",
        "project_name": "Star Residences Two",
        "address": "Jalan Yap Kwan Seng, KLCC, Kuala Lumpur",
        "area_name": "KL City Centre",
        "state": "Kuala_Lumpur",
        "price": 450000,
        "area_sqft": 750,
        "bedrooms": 2,
        "bathrooms": 2,
        "build_year": 2019,
        "property_type": "Condominium",
        "tenure": "Freehold",
        "listing_agent": "Kevin Ooi",
        "listing_status": "active",
        "live_price": 450000,
        "listing_verified_at": "2026-12-16T10:45:54Z",
        "monthly_rent": 4750,
        "rent_asking": 5000,
        "rent_basis": "bedroom_median",
        "rent_confidence": "high",
        "rent_sample_count": 8,
        "rent_source": "Star Residences Two 2BR median (n=8)",
        "monthly_operating_costs": 1129.8,
        "monthly_vacancy": 395.8,
        "monthly_maintenance": 300,
        "loan_amount": 405000,
        "interest_rate_pct": 4.1,
        "total_acquisition_costs": 22734.0,
        "annual_rent": 57000,
        "annual_noi": 43442.4,
        "gross_yield_pct": 12.67,
        "net_yield_pct": 9.65,
        "net_monthly_cash_flow": 1887,
        "cash_invested": 67734.0,
        "cash_on_cash_return_pct": 33.51,
        "dscr": 2.07,
        "stress_net_monthly_cash_flow": 1000,
        "shortlist_eligible": "yes",
        "data_notes": "rent=bedroom_median; rent_conf=high; haircut=5%",
        "sale_scraped_at": "2026-05-09 10:00:00",
        "rent_scraped_at": "2026-12-16T10:33:05Z",
    }


class AnalysisColumnTests(unittest.TestCase):
    def test_headers_are_the_requested_labels(self):
        self.assertEqual(ac.PROMPT_COLUMN, "ChatGPT Verification Prompt")
        self.assertEqual(
            ac.NET_WORTH_COLUMN,
            "Estimated Monthly Net Worth Improvement (First 5 Years) — RM",
        )

    def test_prompt_and_numeric_net_worth_are_added(self):
        config = scraper.load_config()
        row = sample_row()
        result = ac.add_analysis_columns(row, config)

        self.assertIsInstance(result[ac.NET_WORTH_COLUMN], int)
        prompt = result[ac.PROMPT_COLUMN]
        self.assertIn("42878945", prompt)
        self.assertIn("Star Residences Two", prompt)
        self.assertIn("lelong", prompt.lower())
        self.assertIn("clickbait", prompt.lower())
        self.assertIn("fake", prompt.lower())
        self.assertIn("SHOULD I PROCEED TO THE NEXT STEP", prompt.upper())
        self.assertIn("gross yield", prompt)
        self.assertIn("cash-on-cash ROI", prompt)
        self.assertIn("5-year net-worth improvement", prompt)
        self.assertIn("Klang Valley high-rise gross", prompt)
        self.assertIn("loan principal and down payment are not treated as expenses", prompt)
        # Previous contract described vacancy as not tax-deductible under the
        # legacy full-contract-rent tax mode.  v3.1 defaults to expected
        # collected rent: vacancy is not a deductible expense and is counted
        # once by reducing receipts.  The prompt must disclose the mode.
        self.assertIn("expected_collected_rent", prompt)
        self.assertIn("vacancy is not a deductible expense", prompt)
        self.assertNotIn("\n", prompt)

    def test_missing_data_is_flagged_not_invented(self):
        config = scraper.load_config()
        row = {
            "listing_id": 1,
            "url": "https://example.com/listing",
            "project_name": "No Rent Project",
            "price": 500000,
        }
        result = ac.add_analysis_columns(
            row, config, missing_reason="no comparable project rent",
        )
        self.assertEqual(
            result[ac.NET_WORTH_COLUMN],
            "MISSING — no comparable project rent",
        )
        self.assertIn("could not be scored", result[ac.PROMPT_COLUMN])
        self.assertIn("do not invent", result[ac.PROMPT_COLUMN].lower())

    def test_negative_net_worth_is_allowed(self):
        config = scraper.load_config()
        row = sample_row()
        row.update({
            "monthly_rent": 1500,
            "monthly_operating_costs": 1250,
            "monthly_vacancy": 125,
            "annual_rent": 18000,
        })
        result = ac.add_analysis_columns(row, config)
        self.assertLess(result[ac.NET_WORTH_COLUMN], 0)
        self.assertIsInstance(result[ac.NET_WORTH_COLUMN], int)

    def test_price_changed_status_is_disclosed(self):
        config = scraper.load_config()
        row = sample_row()
        row.update({
            "listing_status": "price_changed",
            "live_price": 490000,
        })
        result = ac.add_analysis_columns(row, config)
        self.assertIn("asking price changed to RM490,000", result[ac.PROMPT_COLUMN])

    def test_implausible_area_flags_net_worth_missing(self):
        config = scraper.load_config()
        row = sample_row()
        row["area_sqft"] = 800_000
        result = ac.add_analysis_columns(row, config)
        self.assertTrue(
            str(result[ac.NET_WORTH_COLUMN]).startswith("MISSING"),
        )
        self.assertIn("implausible built-up area", result[ac.NET_WORTH_COLUMN])
        self.assertIn("five-year net-worth estimate could not be calculated", result[ac.PROMPT_COLUMN])
        self.assertIn("gross yield", result[ac.PROMPT_COLUMN])


if __name__ == "__main__":
    unittest.main()
