import copy
import sys
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ranking_v3  # noqa: E402
import score  # noqa: E402
import v3_pipeline  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
with open(ROOT / "backend" / "config.yaml", encoding="utf-8") as handle:
    CONFIG = yaml.safe_load(handle)


def scored_row(**overrides):
    row = {
        "listing_id": 1,
        "project_name": "Test",
        "monthly_rent": 3000,
        "net_worth_monthly": 200,
        "net_monthly_cash_flow": 200,
        "net_yield_pct": 2.0,
        "cash_on_cash_return_pct": 5.0,
        "stress_dscr": 1.1,
        "rent_listing_count": 10,
        "rent_confidence": "high",
        "score_mrt_access": 7.0,
        "score_building_quality": 6.0,
        "credibility_score": 80,
        "credibility_eligible": "yes",
        "listing_status": "active",
        "gross_yield_pct": 4.0,
        "verification_status": "DETERMINISTIC_ONLY",
        "total_score": 7.77,
        "shortlist_eligible": "yes",
        "listing_agent": "Agent",
        "agent_identifier": "Agent",
        "price": 600000,
        "area_sqft": 900,
        "bedrooms": 3,
        "bathrooms": 2,
        "property_type": "Condominium",
        "layout_type": "standard",
        "state": "Selangor",
        "sale_scraped_at": "2026-12-16T00:00:00Z",
        "rent_observed_at": "2026-12-16T00:00:00Z",
        "detail_fetched_at": "2026-12-16T00:00:00Z",
        "detail_fields_matched": True,
        "evidence_level": "DETAIL_FIELDS_MATCHED",
        "verification_freshness_status": "ACTIVE",
        "price_semantic_type": "WHOLE_UNIT_ASK",
        "price_semantic_status": "SUPPORTED",
        "price_qualifier": "asking",
        "area_unit_status": "sqft",
        "area_source_unit": "sqft",
        "area_source_value": 900,
        "transaction_type": "SUBSALE",
        "transaction_type_status": "CONFIRMED",
        "project_identity_status": "SUPPORTED",
        "property_type": "Condominium",
        "layout_type": "standard",
        "bedrooms_status": "known",
        "reference_basis": "NEARBY_PROJECT_ASKING",
        "reference_confidence": "NEARBY_PROJECT_ASKING",
        "reference_evidence_kind": "asking_price",
        "reference_insufficient": False,
        "comparable_count": 10,
        "external_comparable_count": 10,
        "external_project_count": 3,
        "price_anomaly_pct": None,
        "cluster_review": False,
        "small_sample_review_triggered": False,
        "compatible_rent_count": 5,
        "independent_rent_count": 5,
        "rent_sample_count": 5,
        "rent_estimate_eligible": True,
        "matched_rent_unit_ids": [f"rent-{i}" for i in range(5)],
        "stress_net_monthly_cash_flow": 50,
        "stress_dscr": 1.1,
        "total_acquisition_costs": 25000,
        "loan_amount": 540000,
        "material_review_required": False,
    }
    row.update(overrides)
    return row


class RankingV3Tests(unittest.TestCase):
    def test_investment_weights_validated(self):
        weights = dict(CONFIG["ranking"]["weights"])
        score.validate_investment_weights(weights)
        bad = dict(weights)
        bad["net_worth_5y"] = 0.5
        with self.assertRaises(ValueError):
            score.validate_investment_weights(bad)
        with self.assertRaises(ValueError):
            score.validate_investment_weights({"net_worth_5y": 1.0})

    def test_no_price_reward_component(self):
        self.assertNotIn("price_vs_similar", score.INVESTMENT_WEIGHT_KEYS)

    def test_adjusted_score_formula(self):
        row = scored_row()
        ranking_v3.apply_v3_scores([row], CONFIG)
        expected = row["revised_investment_score"] * 80 / 100
        self.assertAlmostEqual(row["adjusted_score"], round(expected, 2), places=2)
        self.assertEqual(row["total_score"], 7.77)
        self.assertEqual(row["shortlist_eligible"], "yes")
        self.assertEqual(row["default_shortlist_eligible"], "yes")

    def test_negative_net_worth_and_weak_confidence_excluded_from_default(self):
        rows = [
            scored_row(net_worth_monthly=-10),
            scored_row(listing_id=2, rent_confidence="low"),
            scored_row(listing_id=3, listing_status="inactive"),
            scored_row(listing_id=4, credibility_eligible="no"),
            scored_row(listing_id=5, verification_status="AI_FLAGGED"),
            scored_row(listing_id=6),
        ]
        rows[3]["shortlist_eligible"] = "yes"
        ranking_v3.apply_v3_scores(rows, CONFIG)
        for row in rows[:5]:
            self.assertEqual(row["default_shortlist_eligible"], "no", row["listing_id"])

    def test_gross_yield_plausibility_cap_is_preserved(self):
        row = scored_row(gross_yield_pct=29.0, shortlist_eligible="no")
        ranking_v3.apply_v3_scores([row], CONFIG)
        self.assertEqual(row["default_shortlist_eligible"], "no")
        self.assertEqual(row["shortlist_eligible"], "no")

    def test_price_anomaly_does_not_auto_exclude(self):
        row = scored_row(credibility_score=40, credibility_eligible="yes")
        ranking_v3.apply_v3_scores([row], CONFIG)
        self.assertEqual(row["default_shortlist_eligible"], "yes")
        self.assertEqual(row["adjusted_score"], round(row["revised_investment_score"] * 0.4, 2))

    def test_score_helpers_and_components(self):
        self.assertEqual(score.score_net_worth(None), 0.0)
        self.assertEqual(score.score_net_worth(500), 10.0)
        self.assertEqual(score.score_stress_resilience(None), 10.0)
        self.assertEqual(score.score_stress_resilience(1.25), 10.0)
        self.assertEqual(score.score_stress_resilience(0.75), 0.0)
        self.assertGreater(
            score.score_rental_evidence(20, "high"),
            score.score_rental_evidence(20, "low"),
        )
        row = scored_row()
        ranking_v3.apply_v3_scores([row], CONFIG)
        weights = CONFIG["ranking"]["weights"]
        self.assertAlmostEqual(
            score.compute_investment_score(
                net_worth_score=row["net_worth_5y_score"],
                cash_flow_score=row["cash_flow_v3_score"],
                net_yield_score=row["net_yield_v3_score"],
                cash_on_cash_score=row["cash_on_cash_score"],
                rental_evidence_score=row["rental_evidence_score"],
                stress_resilience_score=row["stress_resilience_score"],
                connectivity_age_score=row["connectivity_age_score"],
                weights=weights,
            ),
            row["revised_investment_score"],
            delta=0.02,
        )

    def test_ranking_key_uses_unrounded_values(self):
        rows = [
            scored_row(listing_id=1, credibility_score=80),
            scored_row(listing_id=2, credibility_score=80),
        ]
        ranking_v3.apply_v3_scores(rows, CONFIG)
        rows[0]["_adjusted_score_raw"] = 50.0001
        rows[1]["_adjusted_score_raw"] = 50.0
        self.assertGreater(ranking_v3.ranking_key(rows[0]), ranking_v3.ranking_key(rows[1]))

    def test_supported_ai_corrected_price_recalculates_financials(self):
        row = {
            "listing_id": 1,
            "property_type": "Condominium",
            "area_sqft": 900,
            "price": 600_000,
            "price_original": 600_000,
            "monthly_rent": 3000,
            "maintenance_psf": 0.35,
            "net_worth_monthly": None,
            "rent_confidence": "high",
            "rent_listing_count": 10,
            "sale_scraped_at": "2026-12-16T00:00:00Z",
            "data_notes": "",
        }
        changed = v3_pipeline.apply_reliable_ai_price(
            row, CONFIG, new_price=500_000,
        )
        self.assertTrue(changed)
        self.assertEqual(row["price"], 500_000)
        self.assertEqual(row["price_original"], 600_000)
        self.assertEqual(row["psf"], 555.56)
        self.assertEqual(row["price_corrected_by_ai"], "yes")
        self.assertEqual(row["requires_manual_verification"], "yes")
        self.assertIsNotNone(row["net_worth_monthly"])
        self.assertEqual(row["loan_amount"], 450_000)


if __name__ == "__main__":
    unittest.main()
