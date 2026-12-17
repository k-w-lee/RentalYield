import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import rent_proxy as rp  # noqa: E402


def card(
    listing_id=1, rent=2200, bedrooms=3, area=1000, title="Ken Bangsar",
    type_code="RENT", price=None, address="Bangsar, Kuala Lumpur",
):
    return {
        "listingData": {
            "id": listing_id,
            "localizedTitle": title,
            "typeCode": type_code,
            "price": price if price is not None else {"value": rent, "pretty": f"RM {rent:,} /mo"},
            "listingFeatures": [
                [{"text": str(bedrooms), "dataAutomationId": "listing-card-v2-bedrooms"}],
                {"text": f"{area:,} sqft", "dataAutomationId": "listing-card-v2-area"},
                {"text": "Built: 2015", "dataAutomationId": "listing-card-v2-build-year"},
            ],
            "fullAddress": address,
            "additionalData": {"districtText": "Bangsar", "regionText": "Kuala Lumpur"},
            "url": f"https://www.propertyguru.com.my/property-listing/x-{listing_id}",
        },
        "gaProduct": {"price": str(rent)},
    }


class ParseTests(unittest.TestCase):
    def test_current_rent_card_schema(self):
        parsed = rp.parse_listing_card(card())
        self.assertEqual(parsed["rent"], 2200.0)
        self.assertEqual(parsed["bedrooms"], 3)
        self.assertEqual(parsed["area_sqft"], 1000.0)
        self.assertEqual(parsed["district"], "Bangsar")
        self.assertEqual(parsed["region"], "Kuala Lumpur")
        self.assertEqual(parsed["url"], "https://www.propertyguru.com.my/property-listing/x-1")

    def test_sale_card_is_rejected(self):
        self.assertIsNone(rp.parse_listing_card(card(type_code="SALE")))

    def test_absurd_sale_price_in_rent_result_is_rejected(self):
        self.assertIsNone(rp.parse_listing_card(card(rent=201100)))

    def test_implausible_rent_psf_is_rejected(self):
        self.assertIsNone(rp.parse_listing_card(card(rent=100000, area=1000)))
        self.assertIsNone(rp.parse_listing_card(card(rent=500, area=5000)))

    def test_listing_data_price_beats_ga_product(self):
        parsed = rp.parse_listing_card(card(rent=1800, price={"value": 2000}))
        self.assertEqual(parsed["rent"], 2000.0)

    def test_missing_id_rejected(self):
        self.assertIsNone(rp.parse_listing_card(card(listing_id=None)))


class SearchMetadataTests(unittest.TestCase):
    def test_rent_url_is_project_keyword(self):
        url = rp.build_rent_url("Ken Bangsar")
        self.assertIn("freetext=Ken+Bangsar", url)
        self.assertNotIn("_freetextDisplay", url)
        self.assertNotIn("districtCode", url)


class MedianAndOutlierTests(unittest.TestCase):
    def test_medians_by_bedroom(self):
        listings = [
            {"rent": 1800, "bedrooms": 2, "area_sqft": 800},
            {"rent": 2000, "bedrooms": 2, "area_sqft": 850},
            {"rent": 2600, "bedrooms": 3, "area_sqft": 1000},
            {"rent": 2800, "bedrooms": 3, "area_sqft": 1100},
            {"rent": 3000, "bedrooms": 3, "area_sqft": 1200},
        ]
        summary = rp.calculate_median_rent(listings)
        self.assertEqual(summary["2"]["median_rent"], 1900.0)
        self.assertEqual(summary["3"]["median_rent"], 2800.0)
        self.assertEqual(summary["3"]["count"], 3)
        self.assertIsNotNone(summary["project_median_rent_psf"])

    def test_extreme_outlier_removed_within_bedroom_group(self):
        listings = [
            {"rent": 1800, "bedrooms": 3, "area_sqft": 1000},
            {"rent": 1900, "bedrooms": 3, "area_sqft": 1000},
            {"rent": 2000, "bedrooms": 3, "area_sqft": 1000},
            {"rent": 9000, "bedrooms": 3, "area_sqft": 1000},
        ]
        cleaned = rp._filter_rent_outliers(listings)
        self.assertEqual(len(cleaned), 3)

    def test_small_group_is_not_over_filtered(self):
        listings = [
            {"rent": 1000, "bedrooms": 3, "area_sqft": 1000},
            {"rent": 1800, "bedrooms": 3, "area_sqft": 1000},
        ]
        self.assertEqual(len(rp._filter_rent_outliers(listings)), 2)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "rent.db")
        rp.create_rent_cache_schema(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _listings(self):
        return [
            {"id": i, "rent": rent, "bedrooms": 3, "area_sqft": area,
             "project_title": "Ken Bangsar", "district": "Bangsar",
             "region": "Kuala Lumpur", "url": f"u{i}", "source_query": "Ken Bangsar",
             "whole_unit_status": "whole", "rental_frequency": "monthly",
             "area_unit_status": "sqft",
             "layout_type": "standard", "property_type": "Condominium",
             "observed_at": "2026-12-16T00:00:00Z"}
            for i, (rent, area) in enumerate(
                [(2800, 1000), (3000, 1000), (3200, 1000), (3100, 1000), (2900, 1000)]
            )
        ]

    def test_cache_lookup_and_confidence(self):
        rp.replace_project_rents(self.db, "Ken Bangsar", self._listings())
        lookup = rp.RentLookup(self.db)
        result = lookup.lookup("Ken Bangsar", 3, 1000)
        # v3.1: monthly_rent is the qualified contract estimate after the
        # configured 5% haircut; the raw asking median is exported separately.
        self.assertEqual(result["raw_median_asking_rent"], 3000.0)
        self.assertEqual(result["monthly_rent"], 2850.0)
        self.assertEqual(result["rent_haircut_pct"], 5.0)
        self.assertEqual(result["rent_basis"], "compatible_direct_median")
        self.assertEqual(result["rent_confidence"], "high")
        self.assertEqual(result["compatible_rent_count"], 5)
        self.assertEqual(result["independent_rent_count"], 5)

    def test_missing_bedroom_uses_psf_not_project_all_bedroom_median(self):
        # Previous contract used a project rent-PSF fallback for a missing
        # bedroom group.  v3.1 T28: cross-bedroom fallback is indicative only
        # and never a qualified estimate.
        rp.replace_project_rents(self.db, "Ken Bangsar", self._listings())
        lookup = rp.RentLookup(self.db, min_psf_comparables=3)
        result = lookup.lookup("Ken Bangsar", 2, 800)
        self.assertIsNone(result["monthly_rent"])
        self.assertEqual(result["rent_confidence"], "none")
        self.assertIn("bedroom_mismatch", result["rent_exclusion_reason"])

    def test_no_psf_data_means_no_rent_for_known_bedroom(self):
        listings = self._listings()
        for item in listings:
            item["area_sqft"] = None
        rp.replace_project_rents(self.db, "Ken Bangsar", listings)
        lookup = rp.RentLookup(self.db)
        no_area = lookup.lookup("Ken Bangsar", 2, 800)
        self.assertIsNone(no_area["monthly_rent"])
        unknown_bed = lookup.lookup("Ken Bangsar", None, 800)
        self.assertIsNone(unknown_bed["monthly_rent"])

    def test_large_unknown_bedroom_needs_exact_comp(self):
        rp.replace_project_rents(self.db, "Ken Bangsar", self._listings())
        lookup = rp.RentLookup(self.db, min_psf_comparables=3)
        # A 5BR sale unit must not borrow the whole project's rent psf.
        self.assertIsNone(lookup.lookup("Ken Bangsar", 5, 2500)["monthly_rent"])

    def test_single_comparable_is_low_confidence(self):
        one = [{"id": 1, "rent": 2800, "bedrooms": 3, "area_sqft": 1000,
                "project_title": "Single", "url": "u", "source_query": "Single",
                "whole_unit_status": "whole", "rental_frequency": "monthly",
                "layout_type": "standard", "observed_at": "2026-12-16T00:00:00Z"}]
        rp.replace_project_rents(self.db, "Single", one)
        lookup = rp.RentLookup(self.db)
        result = lookup.lookup("Single", 3, 1000)
        # v3.1 confidence: one independent compatible unit is INDICATIVE and
        # cannot produce a qualified financial estimate.
        self.assertEqual(result["rent_confidence"], "indicative")
        self.assertEqual(result["independent_rent_count"], 1)
        self.assertIsNone(result["monthly_rent"])

    def test_ttl_freshness(self):
        rp.replace_project_rents(self.db, "Ken Bangsar", self._listings())
        self.assertTrue(rp.is_project_rent_fresh(self.db, "Ken Bangsar", 31))
        future = datetime.now(timezone.utc) + timedelta(days=40)
        self.assertFalse(
            rp.is_project_rent_fresh(self.db, "Ken Bangsar", 31, now=future)
        )

    def test_zero_result_search_is_fresh_but_has_no_rent(self):
        rp.replace_project_rents(self.db, "No Rent Project", [], meta={"status": "ok"})
        lookup = rp.RentLookup(self.db)
        self.assertIsNone(lookup.lookup("No Rent Project", 3, 900)["monthly_rent"])
        self.assertTrue(rp.is_project_rent_fresh(self.db, "No Rent Project", 31))


class MigrationTests(unittest.TestCase):
    def test_v1_cache_is_backed_up_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "old.db")
            conn = sqlite3.connect(db)
            conn.executescript("""
                CREATE TABLE rent_cache (
                    project_name TEXT NOT NULL, bedrooms INTEGER NOT NULL,
                    median_rent REAL, listing_count INTEGER, scraped_at TEXT,
                    PRIMARY KEY (project_name, bedrooms)
                );
                CREATE TABLE rent_project_listings (
                    project_name TEXT NOT NULL, listing_id INTEGER NOT NULL,
                    rent REAL, bedrooms INTEGER, area_sqft REAL, address TEXT,
                    url TEXT, scraped_at TEXT,
                    PRIMARY KEY (project_name, listing_id)
                );
                INSERT INTO rent_cache VALUES ('Bad Project', 3, 201100, 2, '2026-05-19');
                INSERT INTO rent_project_listings VALUES ('Bad Project', 1, 201100, 3, 1000, 'x', 'u', '2026-05-19');
            """)
            conn.commit()
            conn.close()

            rp.create_rent_cache_schema(db)

            conn = sqlite3.connect(db)
            try:
                self.assertEqual(
                    conn.execute("PRAGMA user_version").fetchone()[0],
                    rp.SCHEMA_VERSION,
                )
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM rent_cache").fetchone()[0], 0)
                tables = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )}
            finally:
                conn.close()
            self.assertIn("rent_project_stats", tables)
            self.assertTrue(any("v1-backup" in path.name for path in Path(tmp).iterdir()))


if __name__ == "__main__":
    unittest.main()
