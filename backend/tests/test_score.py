import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import score  # noqa: E402

WEIGHTS = {
    "net_cash_flow": 0.25,
    "net_rental_yield": 0.20,
    "rental_demand": 0.15,
    "price_vs_similar": 0.15,
    "mrt_access": 0.10,
    "competition_risk": 0.10,
    "building_quality": 0.05,
}


class ScoreTests(unittest.TestCase):
    def test_weights_must_sum_to_one(self):
        bad = dict(WEIGHTS)
        bad["net_cash_flow"] = 0.30
        with self.assertRaises(ValueError):
            score.validate_weights(bad)

    def test_missing_weight_is_an_error_not_a_silent_default(self):
        missing = dict(WEIGHTS)
        del missing["mrt_access"]
        with self.assertRaises(ValueError):
            score.compute_weighted_score(1, 1, 1, 1, 1, 1, 1, missing)

    def test_negative_weight_rejected(self):
        bad = dict(WEIGHTS)
        bad["mrt_access"] = -0.10
        bad["net_cash_flow"] = 0.45
        with self.assertRaises(ValueError):
            score.validate_weights(bad)

    def test_linear_boundaries(self):
        self.assertEqual(score.score_cash_flow(500), 10.0)
        self.assertEqual(score.score_cash_flow(-100), 0.0)
        self.assertEqual(score.score_cash_flow(250), 5.0)

    def test_net_yield_calibration(self):
        self.assertEqual(score.score_net_yield(3.0), 10.0)
        self.assertEqual(score.score_net_yield(2.4), 8.0)
        self.assertEqual(score.score_net_yield(-1), 0.0)

    def test_rental_demand_uses_full_credit_count(self):
        self.assertEqual(score.score_rental_demand(0), 0.0)
        self.assertEqual(score.score_rental_demand(10), 5.0)
        self.assertEqual(score.score_rental_demand(20), 10.0)
        self.assertEqual(score.score_rental_demand(300), 10.0)

    def test_price_vs_comparable_median(self):
        self.assertEqual(score.score_price_vs_similar(800, 1_000), 10.0)
        self.assertAlmostEqual(score.score_price_vs_similar(1_000, 1_000), 5.0)
        self.assertAlmostEqual(score.score_price_vs_similar(1_200, 1_000), 0.0)
        self.assertEqual(score.score_price_vs_similar(1_500, 1_000), 0.0)
        self.assertEqual(score.score_price_vs_similar(500, 0), 5.0)

    def test_competition_thresholds(self):
        self.assertEqual(score.score_competition(0), 10.0)
        self.assertEqual(score.score_competition(5), 10.0)
        self.assertEqual(score.score_competition(30), 0.0)
        self.assertTrue(0 < score.score_competition(17.5) < 10)

    def test_missing_build_year_is_neutral(self):
        self.assertEqual(score.score_building_quality(None), 5.0)
        self.assertEqual(score.score_building_quality(0), 5.0)
        self.assertEqual(score.score_building_quality(2026), 10.0)
        self.assertEqual(score.score_building_quality(2008), 0.0)

    def test_weighted_sum(self):
        total = score.compute_weighted_score(
            10, 10, 10, 10, 10, 10, 10, WEIGHTS,
        )
        self.assertEqual(total, 10.0)
        total = score.compute_weighted_score(
            0, 0, 0, 0, 0, 0, 0, WEIGHTS,
        )
        self.assertEqual(total, 0.0)
        mixed = score.compute_weighted_score(
            10, 5, 10, 5, 8, 10, 2, WEIGHTS,
        )
        self.assertEqual(mixed, round(
            10 * .25 + 5 * .20 + 10 * .15 + 5 * .15 + 8 * .10 + 10 * .10 + 2 * .05, 2
        ))


if __name__ == "__main__":
    unittest.main()
