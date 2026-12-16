import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import loan  # noqa: E402


class LoanMathsTests(unittest.TestCase):
    def test_zero_rate_uses_straight_line_repayment(self):
        self.assertAlmostEqual(loan.monthly_repayment(120_000, 0, 10), 1_000.0)

    def test_standard_repayment_known_example(self):
        # RM100k, 4%, 30 years is a standard bank-calculator example (~RM477.42).
        self.assertAlmostEqual(loan.monthly_repayment(100_000, 4.0, 30), 477.42, places=2)

    def test_negative_rate_is_rejected(self):
        with self.assertRaises(ValueError):
            loan.monthly_repayment(100_000, -1, 20)

    def test_transfer_duty_tiers(self):
        self.assertEqual(loan.transfer_stamp_duty(100_000), 1_000)
        self.assertEqual(loan.transfer_stamp_duty(500_000), 9_000)
        self.assertEqual(loan.transfer_stamp_duty(600_000), 12_000)
        self.assertEqual(loan.transfer_stamp_duty(1_500_000), 1_000 + 8_000 + 15_000 + 20_000)

    def test_legal_fee_minimum_and_sst(self):
        self.assertEqual(loan.legal_fee(10_000), 540.0)  # RM500 minimum x 1.08
        self.assertAlmostEqual(loan.legal_fee(600_000), 7_830.0)

    def test_acquisition_costs(self):
        result = loan.acquisition_costs(600_000, 540_000)
        self.assertEqual(result["transfer_stamp_duty"], 12_000.0)
        self.assertEqual(result["loan_stamp_duty"], 2_700.0)
        self.assertEqual(result["spa_legal_fee"], 7_830.0)
        self.assertEqual(result["loan_legal_fee"], 7_182.0)
        self.assertEqual(result["total_acquisition_costs"], 30_712.0)

    def test_net_yield_is_noi_over_price_not_cashflow_over_downpayment(self):
        result = loan.net_monthly_cash_flow(
            monthly_rent=2_800,
            purchase_price=600_000,
            down_payment_pct=10,
            annual_rate_pct=4.1,
            tenure_years=35,
            area_sqft=900,
            maintenance_psf=0.40,
            repairs_pct=5,
            vacancy_pct=8.33,
            tax_insurance_monthly=150,
            agent_fee_pct=0,
        )
        opex = 360 + 140 + 233.24 + 150
        expected_noi_yield = (2_800 - opex) * 12 / 600_000 * 100
        self.assertAlmostEqual(result["net_yield_pct"], round(expected_noi_yield, 2), places=2)
        self.assertLess(result["net_yield_pct"], 10)
        self.assertNotAlmostEqual(result["net_yield_pct"], result["cash_on_cash_return_pct"], places=1)

    def test_cash_invested_includes_transaction_costs(self):
        result = loan.net_monthly_cash_flow(
            monthly_rent=2_800, purchase_price=600_000, down_payment_pct=10,
            annual_rate_pct=4.1, tenure_years=35, area_sqft=900,
            maintenance_psf=0.40, repairs_pct=5, vacancy_pct=8.33,
            tax_insurance_monthly=150, agent_fee_pct=0,
        )
        self.assertAlmostEqual(
            result["cash_invested"],
            result["down_payment"] + result["total_acquisition_costs"],
            places=2,
        )

    def test_stress_rate_lowers_cash_flow_and_dscr(self):
        result = loan.net_monthly_cash_flow(
            monthly_rent=2_800, purchase_price=600_000, down_payment_pct=10,
            annual_rate_pct=4.1, tenure_years=35, area_sqft=900,
            maintenance_psf=0.40, repairs_pct=5, vacancy_pct=8.33,
            tax_insurance_monthly=150, agent_fee_pct=0,
            stress_annual_rate_pct=5.1,
        )
        self.assertLess(result["stress_net_monthly_cash_flow"], result["net_monthly_cash_flow"])
        self.assertLess(result["stress_dscr"], result["dscr"])
        self.assertEqual(result["stress_interest_rate_pct"], 5.1)

    def test_empty_rent_produces_negative_operating_cash_flow(self):
        result = loan.net_monthly_cash_flow(
            monthly_rent=0, purchase_price=600_000, down_payment_pct=10,
            annual_rate_pct=4.1, tenure_years=35, area_sqft=900,
            maintenance_psf=0.40, repairs_pct=5, vacancy_pct=8.33,
            tax_insurance_monthly=150, agent_fee_pct=0,
        )
        self.assertLess(result["net_monthly_cash_flow"], 0)
        self.assertEqual(result["net_yield_pct"], -1.02)

    def test_monthly_repayment_decreases_with_longer_tenure(self):
        short = loan.monthly_repayment(500_000, 4.1, 25)
        long = loan.monthly_repayment(500_000, 4.1, 35)
        self.assertLess(long, short)
        self.assertFalse(math.isnan(long))


if __name__ == "__main__":
    unittest.main()
