import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pg_common as pgb  # noqa: E402
import rent_proxy as rp  # noqa: E402
import scraper  # noqa: E402


def sale_entry(
    listing_id=1, price=204000, area=818, title="Maya Bay Residences @ Gamuda Cove",
    region="Selangor", type_code="SALE", price_override=None,
):
    return {
        "listingData": {
            "id": listing_id,
            "localizedTitle": title,
            "typeCode": type_code,
            "price": {"value": price if price_override is None else price_override},
            "bedrooms": 3,
            "bathrooms": 2,
            "floorArea": area,
            "listingFeatures": [
                [{"text": "3", "dataAutomationId": "listing-card-v2-bedrooms"}],
                {"text": f"{area:,} sqft", "dataAutomationId": "listing-card-v2-area"},
                {"text": "Service Residence", "dataAutomationId": "listing-card-v2-unit-type"},
                {"text": "Leasehold", "dataAutomationId": "listing-card-v2-tenure"},
                {"text": "Built: 2024", "dataAutomationId": "listing-card-v2-build-year"},
            ],
            "badges": [{"text": "Completion: 2024"}],
            "additionalData": {
                "districtText": "Dengkil", "regionText": region,
            },
            "fullAddress": "Bandar Gamuda Cove, Dengkil, Selangor",
            "url": f"https://www.propertyguru.com.my/property-listing/x-{listing_id}",
            "agent": {"name": "Agent A"},
        },
        "gaProduct": {"price": "204000"},
    }


class UrlAndParseTests(unittest.TestCase):
    def setUp(self):
        self.config = scraper.load_config()

    def test_sale_url_keyword_uses_freetext(self):
        url = scraper.build_sale_url(None, "Jalan Klang Lama (Old Klang Road)", 1, self.config)
        self.assertIn("freetext=Jalan+Klang+Lama+%28Old+Klang+Road%29", url)
        self.assertNotIn("_freetextDisplay", url)

    def test_current_sale_schema_is_parsed(self):
        parsed = scraper.parse_sale_listing(
            sale_entry(), "Dengkil", "Selangor", None, self.config,
        )
        self.assertEqual(parsed["build_year"], 2024)
        self.assertEqual(parsed["property_type"], "Service Residence")
        self.assertEqual(parsed["tenure"], "Leasehold")
        self.assertEqual(parsed["bedrooms"], 3)
        self.assertEqual(parsed["listing_region"], "Selangor")
        self.assertEqual(parsed["listing_district"], "Dengkil")

    def test_out_of_scope_region_rejected(self):
        parsed = scraper.parse_sale_listing(
            sale_entry(region="Johor"), "Ampang", "Selangor", None, self.config,
        )
        self.assertIsNone(parsed)

    def test_rent_card_rejected(self):
        self.assertIsNone(scraper.parse_sale_listing(
            sale_entry(type_code="RENT"), "Dengkil", "Selangor", None, self.config,
        ))

    def test_price_above_config_rejected(self):
        self.assertIsNone(scraper.parse_sale_listing(
            sale_entry(price=1_200_000), "Dengkil", "Selangor", None, self.config,
        ))

    def test_missing_area_rejected(self):
        self.assertIsNone(scraper.parse_sale_listing(
            sale_entry(area=0), "Dengkil", "Selangor", None, self.config,
        ))

    def test_maintenance_by_type(self):
        self.assertEqual(scraper.maintenance_psf_for("Service Residence", self.config), 0.40)
        self.assertEqual(scraper.maintenance_psf_for("Condominium", self.config), 0.35)
        self.assertEqual(scraper.maintenance_psf_for("Unknown", self.config), 0.35)

    def test_legacy_unknown_bedroom_value_is_normalised(self):
        self.assertIsNone(scraper._bedroom_count(-1))
        self.assertIsNone(scraper._bedroom_count(None))
        self.assertEqual(scraper._bedroom_count(0), 0)
        self.assertEqual(scraper._bedroom_count(3), 3)


class StateSchemaTests(unittest.TestCase):
    def test_state_qualified_area_progress_keys_do_not_collide(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "state.db")
            scraper.create_state_schema(db)
            scraper.upsert_scrape_state(db, "Kuala_Lumpur", "Cheras", "sale", True, 1, 1)
            scraper.upsert_scrape_state(db, "Selangor", "Cheras", "sale", True, 2, 2)
            kl = scraper.get_scrape_state(db, "Kuala_Lumpur", "Cheras")
            sel = scraper.get_scrape_state(db, "Selangor", "Cheras")
            self.assertEqual(kl["last_page"], 1)
            self.assertEqual(sel["last_page"], 2)

    def test_legacy_state_table_is_migrated(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "state.db")
            conn = sqlite3.connect(db)
            conn.executescript("""
                CREATE TABLE scrape_state (
                    area_name TEXT NOT NULL, listing_type TEXT NOT NULL DEFAULT 'sale',
                    completed INTEGER NOT NULL DEFAULT 0, last_page INTEGER NOT NULL DEFAULT 0,
                    total_pages INTEGER NOT NULL DEFAULT 0, scraped_at TEXT,
                    PRIMARY KEY (area_name, listing_type)
                );
                CREATE TABLE sale_listings (
                    listing_id INTEGER PRIMARY KEY, listing_url TEXT, project_name TEXT NOT NULL,
                    price REAL, area_sqft REAL, bedrooms INTEGER, bathrooms INTEGER,
                    address TEXT, state TEXT, area_name TEXT, district_code TEXT,
                    build_year INTEGER, property_type TEXT, tenure TEXT,
                    listing_agent TEXT, scraped_at TEXT
                );
                INSERT INTO scrape_state VALUES ('Cheras', 'sale', 1, 5, 5, '2026-05-19');
                INSERT INTO sale_listings
                    (listing_id, state, area_name, project_name)
                    VALUES (1, 'Kuala_Lumpur', 'Cheras', 'Test');
            """)
            conn.commit()
            conn.close()
            scraper.create_state_schema(db)
            state = scraper.get_scrape_state(db, "Kuala_Lumpur", "Cheras")
            self.assertTrue(state["completed"])
            columns = [
                row[1] for row in sqlite3.connect(db).execute("PRAGMA table_info(scrape_state)")
            ]
            self.assertIn("state", columns)
            sale_columns = [
                row[1] for row in sqlite3.connect(db).execute("PRAGMA table_info(sale_listings)")
            ]
            self.assertIn("listing_region", sale_columns)


class DedupTests(unittest.TestCase):
    def test_id_url_and_unit_fingerprint(self):
        # Previous contract collapsed any identical project/price/bedrooms/area
        # fingerprint.  v3.1 T13 retains distinct units; only confirmed
        # listing-ID/URL/physical-unit-token duplicates are removed.
        rows = [
            {"listing_id": 1, "listing_url": "u1", "project_name": "A", "price": 500, "area_sqft": 800, "bedrooms": 2},
            {"listing_id": 1, "listing_url": "u1", "project_name": "A", "price": 500, "area_sqft": 800, "bedrooms": 2},
            {"listing_id": 2, "listing_url": "u1", "project_name": "A", "price": 500, "area_sqft": 800, "bedrooms": 2},
            {"listing_id": 3, "listing_url": "u3", "project_name": "A", "price": 500, "area_sqft": 800, "bedrooms": 2},
            {"listing_id": 4, "listing_url": "u4", "project_name": "A", "price": 510, "area_sqft": 800, "bedrooms": 2},
        ]
        result = scraper.deduplicate_listings(rows)
        self.assertEqual([row["listing_id"] for row in result], [1, 3, 4])


class EndToEndMetricsTests(unittest.TestCase):
    def test_rent_join_metrics_and_unscored_split(self):
        config = scraper.load_config()
        with tempfile.TemporaryDirectory() as tmp:
            state_db = str(Path(tmp) / "state.db")
            rent_db = str(Path(tmp) / "rent.db")
            scraper.create_state_schema(state_db)
            rp.create_rent_cache_schema(rent_db)

            rent_listings = [
                {"id": 100 + i, "rent": rent, "bedrooms": 3, "area_sqft": 900,
                 "project_title": "Ken Bangsar", "district": "Bangsar",
                 "region": "Kuala Lumpur", "url": f"u{100 + i}", "source_query": "Ken Bangsar",
                 "whole_unit_status": "whole", "rental_frequency": "monthly",
                 "layout_type": "standard", "property_type": "Condominium",
                 "observed_at": "2026-12-16T00:00:00Z"}
                for i, rent in enumerate([2800, 3000, 3200, 3100, 2900])
            ]
            rp.replace_project_rents(rent_db, "Ken Bangsar", rent_listings)
            high_yield_listings = [
                {"id": 200 + i, "rent": rent, "bedrooms": 3, "area_sqft": 900,
                 "project_title": "High Yield Project", "district": "Bangsar",
                 "region": "Kuala Lumpur", "url": f"h{200 + i}",
                 "source_query": "High Yield Project",
                 "whole_unit_status": "whole", "rental_frequency": "monthly",
                 "layout_type": "standard", "property_type": "Condominium",
                 "observed_at": "2026-12-16T00:00:00Z"}
                for i, rent in enumerate([9800, 10000, 10200, 10100, 9900])
            ]
            rp.replace_project_rents(rent_db, "High Yield Project", high_yield_listings)

            sales = [
                {"listing_id": 1, "listing_url": "s1", "project_name": "Ken Bangsar",
                 "price": 600000, "area_sqft": 900, "bedrooms": 3, "bathrooms": 2,
                 "address": "Bangsar", "state": "Kuala_Lumpur", "area_name": "Bangsar",
                 "build_year": 2015, "property_type": "Condominium", "tenure": "Freehold",
                 "listing_region": "Kuala Lumpur", "listing_district": "Bangsar"},
                {"listing_id": 2, "listing_url": "s2", "project_name": "Ken Bangsar",
                 "price": 650000, "area_sqft": 900, "bedrooms": 3, "bathrooms": 2,
                 "address": "Bangsar", "state": "Kuala_Lumpur", "area_name": "Bangsar",
                 "build_year": 2015, "property_type": "Condominium", "tenure": "Freehold",
                 "listing_region": "Kuala Lumpur", "listing_district": "Bangsar"},
                {"listing_id": 3, "listing_url": "s3", "project_name": "Ken Bangsar",
                 "price": 700000, "area_sqft": 900, "bedrooms": 3, "bathrooms": 2,
                 "address": "Bangsar", "state": "Kuala_Lumpur", "area_name": "Bangsar",
                 "build_year": 2015, "property_type": "Condominium", "tenure": "Freehold",
                 "listing_region": "Kuala Lumpur", "listing_district": "Bangsar"},
                {"listing_id": 4, "listing_url": "s4", "project_name": "No Rent Project",
                 "price": 500000, "area_sqft": 900, "bedrooms": 3, "bathrooms": 2,
                 "address": "Bangsar", "state": "Kuala_Lumpur", "area_name": "Bangsar",
                 "build_year": 2015, "property_type": "Condominium", "tenure": "Freehold",
                 "listing_region": "Kuala Lumpur", "listing_district": "Bangsar"},
                {"listing_id": 5, "listing_url": "s5",
                 "project_name": "RM 260K Studio【High ROI 14%】Near University + Mall",
                 "price": 260000, "area_sqft": 600, "bedrooms": 1, "bathrooms": 1,
                 "address": "Sepang", "state": "Selangor", "area_name": "Sepang",
                 "build_year": 2024, "property_type": "Service Residence", "tenure": "Leasehold",
                 "listing_region": "Selangor", "listing_district": "Sepang"},
                {"listing_id": 6, "listing_url": "s6", "project_name": "High Yield Project",
                 "price": 500000, "area_sqft": 900, "bedrooms": 3, "bathrooms": 2,
                 "address": "Bangsar", "state": "Kuala_Lumpur", "area_name": "Bangsar",
                 "build_year": 2015, "property_type": "Condominium", "tenure": "Freehold",
                 "listing_region": "Kuala Lumpur", "listing_district": "Bangsar"},
            ]
            scraper.upsert_sale_listings(state_db, sales, scraped_at="2026-12-16T00:00:00Z")

            with mock.patch.object(scraper, "RENT_CACHE_DB", Path(rent_db)):
                scored, unscored = scraper.calculate_all_metrics(state_db, config)

            self.assertEqual(len(scored), 4)
            self.assertEqual(len(unscored), 2)
            reasons = {row["listing_id"]: row["unscored_reason"] for row in unscored}
            self.assertEqual(reasons[4], "no compatible medium/high rent estimate")
            self.assertEqual(reasons[5], "marketing title used as project name")

            high_yield = next(row for row in scored if row["listing_id"] == 6)
            self.assertEqual(high_yield["shortlist_eligible"], "no")
            self.assertIn("plausibility cap", high_yield["data_notes"])
            self.assertIsInstance(high_yield[scraper.analysis.NET_WORTH_COLUMN], int)
            self.assertIn(scraper.analysis.PROMPT_COLUMN, high_yield)
            for row in unscored:
                for field in scraper.UNSCORED_FIELDS:
                    self.assertIn(field, row)
                self.assertTrue(
                    str(row[scraper.analysis.NET_WORTH_COLUMN]).startswith("MISSING"),
                )

            for row in (row for row in scored if row["listing_id"] != 6):
                self.assertEqual(row["monthly_rent"], 2850.0)  # 3000 x (1 - 5%)
                self.assertEqual(row["rent_confidence"], "high")
                self.assertEqual(row["shortlist_eligible"], "yes")
                self.assertLess(row["net_yield_pct"], 10.0)
                expected_yield = row["annual_noi"] / row["price"] * 100
                self.assertAlmostEqual(row["net_yield_pct"], expected_yield, delta=0.02)
                self.assertNotAlmostEqual(
                    row["net_yield_pct"], row["cash_on_cash_return_pct"], places=2,
                )
                self.assertEqual(row["price_comp_count"], 2)
                self.assertGreater(row["total_score"], 0)
            for row in scored:
                for field in scraper.SCORED_FIELDS:
                    self.assertIn(field, row)
            self.assertTrue(any(row["price_comp_count"] == 2 for row in scored))
            self.assertTrue(all(
                row["sale_listing_count"] == 2 for row in scored
                if row["listing_id"] != 6
            ))


class LiveVerificationTests(unittest.TestCase):
    @staticmethod
    def _page(listing_id=None, price=None, status="ACT"):
        page_data = {"data": {}}
        if listing_id is not None:
            page_data["data"]["listingData"] = {
                "listingId": str(listing_id),
                "statusCode": status,
                "price": price,
                "floorArea": 900,
                "bedrooms": 3,
                "propertyName": "Test Project",
            }
        payload = {"props": {"pageProps": {"pageData": page_data}}}
        return (
            '<html><script id="__NEXT_DATA__" type="application/json">'
            + __import__("json").dumps(payload) + "</script></html>"
        )

    def test_active_listing_detected_with_price(self):
        class Response:
            status_code = 200
            url = "https://www.propertyguru.com.my/property-listing/test-123"
            text = LiveVerificationTests._page(123, 500000)

        class FakeScraper:
            def get(self, url, timeout=30):
                return Response()

        result = scraper.verify_listing_live(Response.url, 123, FakeScraper())
        self.assertEqual(result["status"], "active")
        self.assertEqual(result["current_price"], 500000.0)

    def test_redirected_dead_listing_is_inactive(self):
        class Response:
            status_code = 200
            url = "https://www.propertyguru.com.my/property-for-sale/at-test-project-1"
            text = LiveVerificationTests._page()

        class FakeScraper:
            def get(self, url, timeout=30):
                return Response()

        result = scraper.verify_listing_live("https://www.propertyguru.com.my/property-listing/test-1", 1, FakeScraper())
        self.assertEqual(result["status"], "inactive")

    def test_shortlist_skips_dead_and_repriced_candidates(self):
        candidates = [
            {"listing_id": 1, "url": "https://www.propertyguru.com.my/property-listing/a-1", "price": 500000},
            {"listing_id": 2, "url": "https://www.propertyguru.com.my/property-listing/b-2", "price": 600000},
            {"listing_id": 3, "url": "https://www.propertyguru.com.my/property-listing/c-3", "price": 700000},
        ]

        class Response:
            def __init__(self, url, text):
                self.url = url
                self.text = text
                self.status_code = 200

        class FakeScraper:
            def get(self, url, timeout=30):
                if url.endswith("-1"):
                    return Response(
                        "https://www.propertyguru.com.my/property-for-sale/at-project-1",
                        LiveVerificationTests._page(),
                    )
                if url.endswith("-2"):
                    return Response(url, LiveVerificationTests._page(2, 610000))
                return Response(url, LiveVerificationTests._page(3, 700000))

        selected, counts = scraper.select_verified_shortlist(
            candidates, FakeScraper(), 10, max_checks=10, delay=0,
        )
        self.assertEqual([row["listing_id"] for row in selected], [3])
        self.assertEqual(counts["inactive"], 1)
        self.assertEqual(counts["price_changed"], 1)
        self.assertEqual(counts["active"], 1)
        self.assertEqual(candidates[0]["listing_status"], "inactive")
        self.assertEqual(candidates[1]["listing_status"], "price_changed")
        self.assertEqual(candidates[2]["listing_status"], "active")


if __name__ == "__main__":
    unittest.main()
