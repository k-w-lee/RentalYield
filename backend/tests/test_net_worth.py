import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import net_worth as nw  # noqa: E402


BASE = dict(
    monthly_rent=3_000,
    monthly_operating_costs=880,
    monthly_vacancy=250,
    loan_amount=450_000,
    annual_rate_pct=0,
    tenure_years=35,
    acquisition_costs=30_000,
    renovation_cost=20_000,
    owner_marginal_tax_percent=25,
    months=60,
    # These tests reproduce the previous documented tax behaviour.  v3.1's
    # default is expected_collected_rent; the legacy full-contract-rent mode
    # remains available explicitly for reproducibility.
    tax_model=nw.TAX_MODEL_LEGACY,
)


class NetWorthTests(unittest.TestCase):
    def test_zero_interest_known_example(self):
        result = nw.estimate_five_year_net_worth(**BASE)
        # 36k annual rent - (880-250) x 12 deductible = 28,440 taxable; tax =
        # 7,110/year; monthly net worth = 3,000 - 880 - 592.50 - 833.33.
        self.assertAlmostEqual(result["total_rent"], 180_000)
        self.assertEqual(result["total_interest"], 0)
        self.assertAlmostEqual(result["total_rental_tax"], 35_550)
        self.assertAlmostEqual(result["total_net_worth_improvement"], 41_650)
        self.assertAlmostEqual(
            result["average_monthly_net_worth_improvement"], 694.1666666666666,
        )
        self.assertEqual(result["rounded_monthly_net_worth_improvement"], 694)

    def test_reducing_balance_interest_is_a_cost(self):
        result = nw.estimate_five_year_net_worth(**{**BASE, "annual_rate_pct": 4.1})
        self.assertAlmostEqual(result["total_interest"], 89_132.38, places=1)
        self.assertLess(result["total_interest"], 450_000 * 0.041 * 5)
        self.assertGreater(result["total_principal_repaid_not_expensed"], 0)
        self.assertAlmostEqual(
            result["total_net_worth_improvement"],
            result["total_rent"]
            - result["total_interest"]
            - result["total_operating_costs"]
            - result["total_rental_tax"]
            - result["total_capex"],
            places=6,
        )
        self.assertEqual(result["rounded_monthly_net_worth_improvement"], -420)

    def test_principal_is_not_subtracted_as_an_expense(self):
        result = nw.estimate_five_year_net_worth(**{**BASE, "annual_rate_pct": 4.1})
        self.assertGreater(result["total_principal_repaid_not_expensed"], 0)
        # Net worth exceeds rent - interest - opex - tax - capex only due to
        # the accounting identity; principal is not an additional deduction.
        self.assertAlmostEqual(
            result["total_net_worth_improvement"],
            result["total_rent"] - result["total_interest"]
            - result["total_operating_costs"] - result["total_rental_tax"]
            - result["total_capex"],
        )
        self.assertGreater(
            result["total_net_worth_improvement"],
            result["total_rent"] - result["total_interest"]
            - result["total_operating_costs"] - result["total_rental_tax"]
            - result["total_capex"] - result["total_principal_repaid_not_expensed"],
        )

    def test_capex_is_spread_over_sixty_months(self):
        without = nw.estimate_five_year_net_worth(
            **{**BASE, "acquisition_costs": 0, "renovation_cost": 0},
        )
        with_capex = nw.estimate_five_year_net_worth(**BASE)
        self.assertAlmostEqual(
            without["average_monthly_net_worth_improvement"]
            - with_capex["average_monthly_net_worth_improvement"],
            50_000 / 60,
        )

    def test_negative_results_are_allowed(self):
        result = nw.estimate_five_year_net_worth(
            **{**BASE, "monthly_rent": 500, "monthly_operating_costs": 900,
               "monthly_vacancy": 100, "acquisition_costs": 0, "renovation_cost": 0},
        )
        self.assertLess(result["average_monthly_net_worth_improvement"], 0)
        self.assertLess(result["rounded_monthly_net_worth_improvement"], 0)

    def test_tax_is_floored_at_zero_for_a_rental_loss(self):
        result = nw.estimate_five_year_net_worth(
            **{**BASE, "monthly_rent": 500, "monthly_operating_costs": 900,
               "monthly_vacancy": 100, "acquisition_costs": 0, "renovation_cost": 0},
        )
        self.assertEqual(result["total_rental_tax"], 0)

    def test_vacancy_is_not_a_tax_deduction(self):
        low_vacancy = nw.estimate_five_year_net_worth(
            **{**BASE, "monthly_operating_costs": 630, "monthly_vacancy": 0},
        )
        high_vacancy = nw.estimate_five_year_net_worth(
            **{**BASE, "monthly_operating_costs": 1130, "monthly_vacancy": 500},
        )
        # Non-vacancy costs are the same 630/month in both cases, so tax is
        # unchanged; vacancy reduces net worth economically but is not a tax
        # deduction.
        self.assertAlmostEqual(
            high_vacancy["total_rental_tax"], low_vacancy["total_rental_tax"],
        )
        self.assertLess(
            high_vacancy["total_net_worth_improvement"],
            low_vacancy["total_net_worth_improvement"],
        )

    def test_rounding_half_up(self):
        self.assertEqual(nw.round_ringgit(0.5), 1)
        self.assertEqual(nw.round_ringgit(-0.5), -1)
        self.assertEqual(nw.round_ringgit(1234.49), 1234)
        self.assertEqual(nw.round_ringgit(1234.5), 1235)

    def test_invalid_inputs(self):
        with self.assertRaises(ValueError):
            nw.estimate_five_year_net_worth(**{**BASE, "months": 0})
        with self.assertRaises(ValueError):
            nw.estimate_five_year_net_worth(**{**BASE, "owner_marginal_tax_percent": 120})
        with self.assertRaises(ValueError):
            nw.estimate_five_year_net_worth(**{**BASE, "monthly_vacancy": 1_000})


if __name__ == "__main__":
    unittest.main()
