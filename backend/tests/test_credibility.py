import sys
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import credibility  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
with open(ROOT / "backend" / "config.yaml", encoding="utf-8") as handle:
    CONFIG = yaml.safe_load(handle)


def make_row(listing_id, price=600_000, bedrooms=3, area=900, **overrides):
    row = {
        "listing_id": listing_id,
        "project_name": "Test Project",
        "listing_title": "Test Project",
        "state": "Selangor",
        "area_name": "Test Area",
        "price": price,
        "area_sqft": area,
        "bedrooms": bedrooms,
        "bathrooms": 2,
        "listing_status": "active",
        "sale_scraped_at": "2026-12-16T00:00:00Z",
        "rent_confidence": "high",
        "rent_listing_count": 20,
        "monthly_rent": 3000,
        # v3.1 explicit evidence semantics.  The old fixture omitted these;
        # semantic price/measurement units are now required for a listing to
        # participate in qualified reference statistics.
        "price_semantic_type": "WHOLE_UNIT_ASK",
        "price_semantic_status": "SUPPORTED",
        "price_qualifier": "asking",
        "area_unit_status": "sqft",
        "area_source_unit": "sqft",
        "area_source_value": area,
        "transaction_type": "SUBSALE",
        "transaction_type_status": "CONFIRMED",
        "project_identity_status": "SUPPORTED",
        "bedrooms_status": "known" if bedrooms else "studio",
        "property_type": "Condominium",
        "layout_type": "standard",
        "compatible_rent_count": 5,
        "independent_rent_count": 5,
        "rent_sample_count": 5,
        "rent_estimate_eligible": True,
        "matched_rent_unit_ids": [f"rent-unit-{i}" for i in range(5)],
        "url": f"https://www.propertyguru.com.my/property-listing/test-{listing_id}",
        "listing_agent": "Agent",
    }
    row.update(overrides)
    return row


def project_rows(subject_price=600_000, count=6, **subject_overrides):
    rows = [make_row(1, price=subject_price, **subject_overrides)]
    for idx in range(2, 2 + count):
        rows.append(make_row(idx, price=600_000))
    return rows


class CredibilityTests(unittest.TestCase):
    def test_clean_listing_is_low_risk(self):
        rows = project_rows()
        credibility.evaluate_listings(rows, CONFIG, checked_at="2026-12-16T00:00:00Z")
        subject = rows[0]
        self.assertEqual(subject["credibility_eligible"], "yes")
        self.assertEqual(subject["risk_level"], "LOW")
        self.assertEqual(subject["_hard_flags"], [])
        self.assertEqual(subject["comparable_count"], 6)
        self.assertEqual(subject["verification_status"], "LIVE_PAGE_ONLY")

    def test_price_anomaly_bands_and_genuine_discount_remains_eligible(self):
        expected = {
            510_000: (10, "LOW"),
            450_000: (25, "MEDIUM"),
            390_000: (40, "HIGH"),
            330_000: (60, "CRITICAL"),
        }
        for price, (penalty, risk) in expected.items():
            rows = project_rows(subject_price=price)
            credibility.evaluate_listings(rows, CONFIG)
            subject = rows[0]
            self.assertEqual(subject["_risk_penalties"]["price_anomaly"], penalty, price)
            self.assertEqual(subject["risk_level"], risk, price)
            self.assertEqual(subject["credibility_eligible"], "yes", price)
            self.assertIn("price_anomaly", subject["risk_reasons"])
            self.assertIsNotNone(subject["comparable_price"])

    def test_price_anomaly_below_15_percent_has_no_penalty(self):
        rows = project_rows(subject_price=516_000)  # 14% below
        credibility.evaluate_listings(rows, CONFIG)
        self.assertEqual(rows[0]["_risk_penalties"]["price_anomaly"], 0)

    def test_minimum_five_credible_comparables_before_penalty(self):
        rows = project_rows(subject_price=300_000, count=4)
        credibility.evaluate_listings(rows, CONFIG)
        subject = rows[0]
        self.assertEqual(subject["comparable_count"], 4)
        self.assertEqual(subject["_risk_penalties"]["price_anomaly"], 0)
        self.assertIn("insufficient_comparables", subject["risk_reasons"])
        # A genuine extreme discount is not a hard fraud flag without enough comps.
        self.assertEqual(subject["credibility_eligible"], "yes")

    def test_subject_and_duplicate_units_are_not_counted_as_comparables(self):
        rows = project_rows(count=5)
        # Duplicate ad for an existing comparable unit (same price/bed/area).
        rows[1]["unit_token"] = "a-12-3"
        duplicate = make_row(99, price=600_000)
        duplicate["unit_token"] = "a-12-3"
        duplicate["project_name"] = "Test Project"
        rows.append(duplicate)
        credibility.evaluate_listings(rows, CONFIG)
        subject = rows[0]
        self.assertEqual(subject["comparable_count"], 5)
        # The duplicate ad is still retained and reported, not silently lost.
        self.assertEqual(subject["_risk_evidence_obj"]["comparables"]["raw_comparable_count"], 5)

    def test_duplicate_advertisements_with_same_unit_token_are_flagged(self):
        rows = project_rows(count=5)
        rows[0]["unit_token"] = "a-12-3"
        rows.append(make_row(99, price=600_000, unit_token="a-12-3"))
        credibility.evaluate_listings(rows, CONFIG)
        duplicate = rows[-1]
        self.assertEqual(duplicate["_duplicate_group_size"], 2)
        self.assertEqual(duplicate["risk_reasons"].count("duplicate_advertisement"), 1)
        self.assertIn("duplicate_advertisement", duplicate["risk_reasons"])

    def test_auction_terms_are_hard_flags_but_negated_auction_is_not(self):
        rows = project_rows()
        rows[0]["listing_title"] = "Bank Lelong Sale"
        credibility.evaluate_listings(rows, CONFIG)
        self.assertIn("auction_confirmed", rows[0]["_hard_flags"])
        self.assertEqual(rows[0]["credibility_eligible"], "no")
        self.assertTrue(rows[0]["verification_status"] == "REJECTED")

        rows = project_rows()
        rows[0]["listing_title"] = "BELOW MARKET - URGENT SALE - NOT AUCTION"
        credibility.evaluate_listings(rows, CONFIG)
        self.assertNotIn("auction_confirmed", rows[0]["_hard_flags"])
        self.assertEqual(rows[0]["credibility_eligible"], "yes")
        self.assertNotEqual(rows[0]["risk_level"], "CRITICAL")
        self.assertIn("not auction", rows[0]["risk_evidence"].lower())

    def test_weak_lelong_marketing_is_not_confirmed_auction(self):
        rows = project_rows()
        rows[0]["listing_title"] = "Lelong Price !! Below Market"
        credibility.evaluate_listings(rows, CONFIG)
        self.assertNotIn("auction_confirmed", rows[0]["_hard_flags"])
        self.assertTrue(rows[0]["_risk_evidence_obj"]["auction"]["weak"])
        self.assertEqual(rows[0]["credibility_eligible"], "yes")
        self.assertEqual(rows[0]["risk_level"], "MEDIUM")

    def test_multilingual_auction_room_and_partial_ownership_flags(self):
        cases = [
            ("银行拍卖", "银行拍卖物业", "auction_confirmed"),
            ("Bilik sewa murah", "Bilik sewa murah", "room_or_partial"),
            ("Limited share", "Partial ownership share", "room_or_partial"),
        ]
        for label, title, flag in cases:
            rows = project_rows()
            rows[0]["listing_title"] = label
            rows[0]["listing_headline"] = title
            credibility.evaluate_listings(rows, CONFIG)
            self.assertIn(flag, rows[0]["_hard_flags"], label)

    def test_bait_price_needs_deep_discount_and_deposit_language(self):
        rows = project_rows(subject_price=300_000)
        rows[0]["listing_title"] = "RM 300K Booking Fee Only"
        # A real parser would classify this value as a booking fee, not a
        # whole-unit asking price.
        rows[0]["price_semantic_type"] = "BOOKING_FEE"
        rows[0]["price_semantic_status"] = "INVALID"
        credibility.evaluate_listings(rows, CONFIG)
        self.assertIn("bait_price", rows[0]["_hard_flags"])
        self.assertEqual(rows[0]["credibility_eligible"], "no")

    def test_starting_price_bait(self):
        # Previous contract: "Starting from RM420K" was hard-flagged bait.
        # New contract: a starting-from price is an unresolved semantic
        # (excluded from qualified statistics and material review), not an
        # automatic fraud/bait verdict for a genuine new launch.
        rows = project_rows(subject_price=420_000)  # 30% discount
        rows[0]["listing_title"] = "Starting from RM 420K"
        rows[0]["price_semantic_type"] = "STARTING_FROM"
        rows[0]["price_semantic_status"] = "UNRESOLVED"
        credibility.evaluate_listings(rows, CONFIG)
        self.assertNotIn("bait_price", rows[0]["_hard_flags"])
        self.assertIn("starting_price_unresolved", rows[0]["risk_reasons"])
        self.assertTrue(rows[0]["material_review_required"])
        self.assertEqual(rows[0]["semantic_price_status"], "UNRESOLVED")

    def test_inactive_invalid_room_and_detail_mismatch(self):
        rows = project_rows()
        rows[0]["listing_status"] = "inactive"
        credibility.evaluate_listings(rows, CONFIG)
        self.assertIn("inactive_listing", rows[0]["_hard_flags"])

        rows = project_rows()
        rows[0]["area_sqft"] = None
        credibility.evaluate_listings(rows, CONFIG)
        self.assertIn("invalid_listing", rows[0]["_hard_flags"])

        rows = project_rows()
        rows[0]["listing_title"] = "Master room for rent"
        credibility.evaluate_listings(rows, CONFIG)
        self.assertIn("room_or_partial", rows[0]["_hard_flags"])

        rows = project_rows()
        rows[0]["detail_fetched_at"] = "2026-12-16T00:00:00Z"
        rows[0]["detail_property_name"] = "Different Project"
        rows[0]["detail_floor_area"] = 900
        rows[0]["detail_bedrooms"] = 3
        rows[0]["detail_price"] = 600_000
        rows[0]["detail_listing_type"] = "SALE"
        credibility.evaluate_listings(rows, CONFIG)
        self.assertIn("material_misrepresentation", rows[0]["_hard_flags"])

    def test_clickbait_lowers_credibility_without_hard_fraud_flag(self):
        rows = project_rows()
        rows[0]["listing_description"] = (
            "Guaranteed occupancy by five-star hotel management. Free RM300k cashback. "
            "High ROI 14%. Book now with 0% downpayment."
        )
        credibility.evaluate_listings(rows, CONFIG)
        self.assertNotIn("material_misrepresentation", rows[0]["_hard_flags"])
        self.assertNotIn("auction_confirmed", rows[0]["_hard_flags"])
        self.assertEqual(rows[0]["credibility_eligible"], "yes")
        self.assertLess(rows[0]["credibility_score"], 100)
        self.assertIn("marketing_clickbait", rows[0]["risk_reasons"])

    def test_stale_and_weak_rental_evidence_are_uncertainty_only(self):
        rows = project_rows()
        rows[0]["listing_status"] = ""
        rows[0]["sale_scraped_at"] = "2025-01-01T00:00:00Z"
        rows[0]["rent_confidence"] = "low"
        rows[0]["rent_listing_count"] = 1
        credibility.evaluate_listings(rows, CONFIG)
        self.assertIn("stale_unverified", rows[0]["risk_reasons"])
        self.assertIn("rental_evidence_weak", rows[0]["risk_reasons"])
        self.assertEqual(rows[0]["credibility_eligible"], "yes")
        self.assertLessEqual(rows[0]["credibility_score"], 100)

    def test_risk_evidence_is_valid_json_and_fields_present(self):
        rows = project_rows()
        credibility.evaluate_listings(rows, CONFIG)
        subject = rows[0]
        for field in (
            "credibility_score", "risk_level", "risk_reasons", "risk_evidence",
            "comparable_price", "price_anomaly_pct", "verification_status",
            "verification_source", "verification_checked_at",
        ):
            self.assertIn(field, subject)
        import json
        parsed = json.loads(subject["risk_evidence"])
        self.assertEqual(parsed["comparables"]["comparable_count"], 6)


if __name__ == "__main__":
    unittest.main()
