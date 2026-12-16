import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pg_common as pgb  # noqa: E402

SAMPLE_ENTRY = {
    "listingData": {
        "id": 123,
        "localizedTitle": "Maya Bay Residences @ Gamuda Cove",
        "price": {"value": 204000, "pretty": "RM 204,000"},
        "bedrooms": 3,
        "bathrooms": 2,
        "floorArea": 818,
        "listingFeatures": [
            [
                {"text": "3+1", "dataAutomationId": "listing-card-v2-bedrooms"},
                {"text": "3", "dataAutomationId": "listing-card-v2-bathrooms"},
            ],
            {"text": "Renovated", "dataAutomationId": "listing-card-v2-other"},
            {"text": "1,000 sqft", "dataAutomationId": "listing-card-v2-area"},
            {"text": "Service Residence", "dataAutomationId": "listing-card-v2-unit-type"},
            {"text": "Leasehold", "dataAutomationId": "listing-card-v2-tenure"},
            {"text": "Built: 2024", "dataAutomationId": "listing-card-v2-build-year"},
        ],
        "badges": [{"text": "Completion: 2024"}],
        "additionalData": {"districtText": "Dengkil", "regionText": "Selangor"},
        "url": "https://www.propertyguru.com.my/property-listing/123",
    },
    "gaProduct": {"price": "204000"},
}


class UrlTests(unittest.TestCase):
    def test_keyword_url_uses_freetext_not_display_only(self):
        url = pgb.build_search_url("sale", 2, freetext="Cheras")
        self.assertIn("freetext=Cheras", url)
        self.assertNotIn("_freetextDisplay", url)
        self.assertIn("page=2", url)

    def test_district_url_does_not_add_keyword(self):
        url = pgb.build_search_url("sale", 1, district_code="15jqp")
        self.assertIn("districtCode=15jqp", url)
        self.assertNotIn("freetext", url)

    def test_rejects_district_and_keyword_together(self):
        with self.assertRaises(ValueError):
            pgb.build_search_url("sale", 1, district_code="x", freetext="Cheras")

    def test_year_filter_is_dynamic(self):
        url = pgb.build_search_url("sale", 1, freetext="Cheras")
        self.assertIn(f"maxTopYear={pgb.current_year()}", url)

    def test_rent_url_has_no_price_filter(self):
        url = pgb.build_search_url("rent", 1, freetext="Ken Bangsar")
        self.assertNotIn("minPrice", url)
        self.assertNotIn("maxPrice", url)


class FeatureTests(unittest.TestCase):
    def test_nested_card_v2_features_are_parsed(self):
        features = pgb.parse_listing_features(SAMPLE_ENTRY["listingData"]["listingFeatures"])
        self.assertEqual(features["bedrooms"], 3)
        self.assertEqual(features["bathrooms"], 3)
        self.assertEqual(features["area_sqft"], 1000.0)
        self.assertEqual(features["property_type"], "Service Residence")
        self.assertEqual(features["tenure"], "Leasehold")
        self.assertEqual(features["build_year"], 2024)

    def test_price_prefers_listing_data_over_ga(self):
        self.assertEqual(pgb.parse_price(SAMPLE_ENTRY), 204000.0)

    def test_type_code(self):
        self.assertIsNone(pgb.listing_type_code(SAMPLE_ENTRY))
        entry = {"listingData": {"property": {"typeCode": "RENT"}}}
        self.assertEqual(pgb.listing_type_code(entry), "RENT")

    def test_badge_build_year(self):
        self.assertEqual(pgb.parse_build_year_from_badges([{"text": "Completion: 2021"}]), 2021)


class ProjectMatchingTests(unittest.TestCase):
    def test_alias_with_generic_words(self):
        self.assertTrue(pgb.project_matches(
            "The Sentral Residences", "Sentral Residences",
        ))

    def test_long_alias(self):
        self.assertTrue(pgb.project_matches(
            "Maya Bay Residences @ Gamuda Cove", "Maya Bay Residences",
        ))

    def test_two_shared_words_are_not_enough(self):
        self.assertFalse(pgb.project_matches(
            "Bukit Bintang Freehold Super Low Dense Fast Completion",
            "Bukit Bintang",
        ))

    def test_unrelated_building_with_shared_word(self):
        self.assertFalse(pgb.project_matches("Ken Bangsar", "Bangsar Hill Park"))

    def test_phase_is_distinct(self):
        self.assertFalse(pgb.project_matches("R&F Princess Cove Phase 2", "R&F Princess Cove Phase 1"))

    def test_phase_must_not_inherit_base_project_rent(self):
        self.assertFalse(pgb.project_matches("OUG Parklane Phase 2", "OUG Parklane"))

    def test_different_tower_name_not_matched(self):
        self.assertFalse(pgb.project_matches("Sunway Geo Residence", "Sunway Geo Avenue"))

    def test_at_location_alias_is_matched(self):
        self.assertTrue(pgb.project_matches("Casa Green @ Bukit Jalil", "Casa Green"))

    def test_parenthetical_alias_is_matched(self):
        self.assertTrue(pgb.project_matches("USJ One (You One)", "USJ One"))

    def test_location_suffix_alias_is_matched(self):
        self.assertTrue(pgb.project_matches("Le Nouvel KLCC", "Le Nouvel"))
        self.assertTrue(pgb.project_matches("De Cemara", "De Cemara apartment setia alam"))

    def test_numbered_phase_is_not_matched(self):
        self.assertFalse(pgb.project_matches("Le Chateau 2", "Le Chateau"))
        self.assertFalse(pgb.project_matches("MKH Boulevard II", "MKH Boulevard"))

    def test_generic_prefix_before_at_does_not_hide_real_name(self):
        self.assertTrue(pgb.project_matches(
            "Plaza Arkadia (Service Residences)", "Service Residence @ Plaza Arkadia",
        ))

    def test_repeated_project_words_are_collapsed(self):
        self.assertTrue(pgb.project_matches(
            "Solaris Dutamas", "Solaris Dutamas Solaris Dutamas",
        ))

    def test_marketing_title_detection(self):
        self.assertTrue(pgb.is_marketing_title(
            "RM 260K Studio【High ROI 14%】Near University + Mall"
        ))
        self.assertFalse(pgb.is_marketing_title("South View"))
        self.assertFalse(pgb.is_marketing_title("Saujana Damansara"))

    def test_one_shared_word_single_token_is_not_match(self):
        self.assertFalse(pgb.project_matches("1 Sentul", "Sentul"))

    def test_area_key_includes_state(self):
        self.assertNotEqual(
            pgb.area_key("Kuala_Lumpur", "Cheras"),
            pgb.area_key("Selangor", "Cheras"),
        )


class PayloadTests(unittest.TestCase):
    def test_page_payload_parsing(self):
        payload = {
            "props": {
                "pageProps": {
                    "pageData": {
                        "resultCount": 2,
                        "data": {
                            "paginationData": {"totalPages": 1, "currentPage": 1},
                            "listingsData": [],
                        },
                    }
                }
            }
        }
        html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></html>'
        page_data, parsed = pgb.extract_page_payload(html)
        self.assertEqual(pgb.page_result_count(page_data), 2)
        self.assertEqual(pgb.page_result_count(page_data), 2)
        self.assertIn("props", parsed)

    def test_region_state_match(self):
        self.assertTrue(pgb.state_matches("Kuala Lumpur", "Kuala_Lumpur"))
        self.assertTrue(pgb.state_matches("", "Selangor"))
        self.assertFalse(pgb.state_matches("Johor", "Selangor"))


if __name__ == "__main__":
    unittest.main()
