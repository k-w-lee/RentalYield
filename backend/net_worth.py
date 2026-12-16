#!/usr/bin/env python3
"""Five-year wealth-creation estimate for a rented Malaysian property (v3.1).

Identity
--------
For each month ``t``::

    MortgagePayment_t = Interest_t + Principal_t
    PreTaxRecurringCF_t = CollectedRent_t - RecurringOperatingCosts_t - MortgagePayment_t
    AfterTaxRecurringCF_t = PreTaxRecurringCF_t - RentalIncomeTax_t
    WealthCreation_t = AfterTaxRecurringCF_t + Principal_t
                       - AllocatedAcquisitionAndRenovationCosts_t

With zero appreciation the five-year monthly wealth creation is
``sum(WealthCreation_t for months 1..60) / 60``.  Loan principal is not a
deduction from wealth: it converts cash into equity.  The down payment is an
asset swap and is neither an expense nor a gain.

Tax modes
---------
``expected_collected_rent`` (default)
    Expected collected receipts are contracted rent less the expected
    vacancy/non-collection buffer.  Vacancy is *not* separately deducted as an
    expense; it is counted exactly once by reducing receipts.  Tax is assessed
    on expected collected receipts less loan interest and deductible
    non-vacancy operating costs.
``full_contract_rent_conservative``
    Reproduces the previous documented behaviour: full contractual rent is
    taxed while vacancy remains a non-deductible economic buffer.  Retained
    for reproducibility and legacy comparison.

The model assumes the purchase price is the initial recognised asset value,
zero appreciation and no separately recognised renovation residual value.
It is a modelled wealth-creation measure, not IRR or CAGR, and not a claim
about actual investment returns.  Actual tax deductibility and the owner's
marginal rate remain configurable assumptions, not verified tax advice.
"""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import loan as loan_mod

TAX_MODEL_EXPECTED = "expected_collected_rent"
TAX_MODEL_LEGACY = "full_contract_rent_conservative"
TAX_MODELS = {TAX_MODEL_EXPECTED, TAX_MODEL_LEGACY}


def round_ringgit(value: float) -> int:
    """Round a float to the nearest whole ringgit (half up)."""
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _finite(name: str, value: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _monthly_schedule(
    loan_amount: float, annual_rate_pct: float, tenure_years: int, months: int,
) -> dict[str, list[float]]:
    payment = (
        loan_mod.monthly_repayment(loan_amount, annual_rate_pct, tenure_years)
        if loan_amount > 0 else 0.0
    )
    term_months = max(int(tenure_years) * 12, 0)
    monthly_rate = annual_rate_pct / 100.0 / 12.0
    balance = loan_amount
    interest: list[float] = []
    principal: list[float] = []
    payments: list[float] = []
    for month_index in range(months):
        if balance <= 0 or month_index >= term_months or payment <= 0:
            interest.append(0.0)
            principal.append(0.0)
            payments.append(0.0)
            continue
        month_interest = balance * monthly_rate
        month_principal = payment - month_interest
        if month_principal < 0:
            month_principal = 0.0
        if month_principal > balance:
            month_principal = balance
        balance -= month_principal
        interest.append(month_interest)
        principal.append(month_principal)
        payments.append(month_interest + month_principal)
    return {
        "interest": interest,
        "principal": principal,
        "payments": payments,
        "balance_after": balance,
        "payment": payment,
    }


def _tax_schedule(
    months: int,
    receipts: float,
    interest: list[float],
    deductible_opex: float,
    tax_percent: float,
) -> tuple[list[float], list[float]]:
    monthly_tax: list[float] = []
    year_tax_totals: list[float] = []
    for chunk_start in range(0, months, 12):
        chunk_months = min(12, months - chunk_start)
        chunk_interest = sum(interest[chunk_start:chunk_start + chunk_months])
        taxable = (
            receipts * chunk_months
            - chunk_interest
            - deductible_opex * chunk_months
        )
        annual_tax = max(taxable, 0.0) * tax_percent / 100.0
        year_tax_totals.append(annual_tax)
        per_month = annual_tax / chunk_months if chunk_months else 0.0
        monthly_tax.extend([per_month] * chunk_months)
    return monthly_tax, year_tax_totals


def estimate_five_year_net_worth(
    *,
    monthly_rent: float,
    monthly_operating_costs: float,
    monthly_vacancy: float,
    loan_amount: float,
    annual_rate_pct: float,
    tenure_years: int,
    acquisition_costs: float,
    renovation_cost: float,
    owner_marginal_tax_percent: float = 25.0,
    months: int = 60,
    tax_model: str = TAX_MODEL_EXPECTED,
    property_appreciation_percent: float = 0.0,
    stress_annual_rate_pct: float | None = None,
    purchase_price: float | None = None,
    monthly_maintenance: float = 0.0,
    monthly_sinking_fund: float = 0.0,
    monthly_repairs_reserve: float = 0.0,
    monthly_other_operating_costs: float = 0.0,
) -> dict[str, Any]:
    """Return the monthly wealth-creation estimate and its full decomposition.

    ``monthly_operating_costs`` is the total recurring non-loan cost including
    the vacancy buffer.  Components are optional reporting inputs; they are
    not used to alter the total.
    """
    months = int(_finite("months", months))
    if months <= 0:
        raise ValueError("months must be positive")
    monthly_rent = _finite("monthly_rent", monthly_rent)
    monthly_operating_costs = _finite("monthly_operating_costs", monthly_operating_costs)
    monthly_vacancy = _finite("monthly_vacancy", monthly_vacancy)
    loan_amount = _finite("loan_amount", loan_amount)
    annual_rate_pct = _finite("annual_rate_pct", annual_rate_pct)
    tenure_years = int(_finite("tenure_years", tenure_years))
    acquisition_costs = _finite("acquisition_costs", acquisition_costs)
    renovation_cost = _finite("renovation_cost", renovation_cost)
    owner_marginal_tax_percent = _finite(
        "owner_marginal_tax_percent", owner_marginal_tax_percent
    )
    property_appreciation_percent = _finite(
        "property_appreciation_percent", property_appreciation_percent
    )
    stress_rate = _finite(
        "stress_annual_rate_pct",
        annual_rate_pct if stress_annual_rate_pct is None else stress_annual_rate_pct,
    )
    purchase_price = (
        None if purchase_price is None else _finite("purchase_price", purchase_price)
    )
    monthly_maintenance = _finite("monthly_maintenance", monthly_maintenance)
    monthly_sinking_fund = _finite("monthly_sinking_fund", monthly_sinking_fund)
    monthly_repairs_reserve = _finite("monthly_repairs_reserve", monthly_repairs_reserve)
    monthly_other_operating_costs = _finite(
        "monthly_other_operating_costs", monthly_other_operating_costs
    )

    if monthly_rent < 0 or monthly_operating_costs < 0:
        raise ValueError("rent and operating costs cannot be negative")
    if monthly_vacancy < 0 or monthly_vacancy > monthly_operating_costs + 1e-9:
        raise ValueError("vacancy must be between zero and operating costs")
    if monthly_vacancy > monthly_rent + 1e-9:
        raise ValueError("vacancy cannot exceed contract rent")
    if owner_marginal_tax_percent < 0 or owner_marginal_tax_percent > 100:
        raise ValueError("owner_marginal_tax_percent must be between 0 and 100")
    if loan_amount < 0 or acquisition_costs < 0 or renovation_cost < 0:
        raise ValueError("loan and capital costs cannot be negative")
    if annual_rate_pct < 0 or stress_rate < 0 or tenure_years <= 0:
        raise ValueError("rate/tenure inputs are invalid")
    if property_appreciation_percent != 0:
        raise ValueError(
            "property_appreciation_percent must be 0: the wealth metric assumes "
            "zero appreciation and does not recognise unverified market gains"
        )
    tax_mode = str(tax_model or TAX_MODEL_EXPECTED).lower()
    if tax_mode not in TAX_MODELS:
        raise ValueError(f"tax_model must be one of {sorted(TAX_MODELS)}")

    expected_collected_rent = max(monthly_rent - monthly_vacancy, 0.0)
    non_vacancy_opex = max(monthly_operating_costs - monthly_vacancy, 0.0)
    legacy = tax_mode == TAX_MODEL_LEGACY
    receipts_for_net_worth = monthly_rent if legacy else expected_collected_rent
    opex_for_net_worth = monthly_operating_costs if legacy else non_vacancy_opex
    receipts_for_tax = monthly_rent if legacy else expected_collected_rent

    schedule = _monthly_schedule(loan_amount, annual_rate_pct, tenure_years, months)
    interest = schedule["interest"]
    principal = schedule["principal"]
    payments = schedule["payments"]
    monthly_tax, year_tax_totals = _tax_schedule(
        months, receipts_for_tax, interest, non_vacancy_opex,
        owner_marginal_tax_percent,
    )

    capex = acquisition_costs + renovation_cost
    monthly_capex = capex / months
    after_tax_cf: list[float] = []
    wealth_creation: list[float] = []
    for index in range(months):
        pre_tax_cf = receipts_for_net_worth - opex_for_net_worth - payments[index]
        after_tax = pre_tax_cf - monthly_tax[index]
        wealth = after_tax + principal[index] - monthly_capex
        after_tax_cf.append(after_tax)
        wealth_creation.append(wealth)

    total_mortgage = sum(payments)
    total_interest = sum(interest)
    total_principal = sum(principal)
    total_tax = sum(monthly_tax)
    total_after_tax_cf = sum(after_tax_cf)
    total_wealth = sum(wealth_creation)
    average_wealth = total_wealth / months
    average_after_tax_cf = total_after_tax_cf / months

    # Legacy comparison series: contractual rent less all operating costs
    # (including vacancy) and legacy tax.  The bridge to wealth creation is
    # explicit and does not add or subtract the down payment.
    legacy_tax, legacy_year_tax = _tax_schedule(
        months, monthly_rent, interest, non_vacancy_opex,
        owner_marginal_tax_percent,
    )
    legacy_wealth = [
        monthly_rent - monthly_operating_costs - interest[index]
        - legacy_tax[index] - monthly_capex
        for index in range(months)
    ]
    legacy_average = sum(legacy_wealth) / months
    average_payment = total_mortgage / months
    legacy_cash_flow_bridge = (
        monthly_rent
        - (monthly_operating_costs - monthly_sinking_fund)
        - average_payment
    )
    bridge_residual = (
        legacy_average
        - (
            legacy_cash_flow_bridge + total_principal / months
            - monthly_sinking_fund - sum(legacy_tax) / months - monthly_capex
        )
    )

    # Stress case: same receipts/opex, stressed loan schedule and stressed
    # interest deduction.  Principal is still equity, so the stress metric is
    # after-tax cash flow (the requested stress output).
    stress_schedule = _monthly_schedule(loan_amount, stress_rate, tenure_years, months)
    stress_tax, _ = _tax_schedule(
        months, receipts_for_tax, stress_schedule["interest"], non_vacancy_opex,
        owner_marginal_tax_percent,
    )
    stress_after_tax = [
        receipts_for_net_worth - opex_for_net_worth
        - stress_schedule["payments"][index] - stress_tax[index]
        for index in range(months)
    ]
    stress_average = sum(stress_after_tax) / months

    purchase_price_value = purchase_price
    if purchase_price_value is not None and purchase_price_value < loan_amount - 1e-6:
        raise ValueError("loan_amount cannot exceed purchase_price")
    down_payment = (
        max(purchase_price_value - loan_amount, 0.0)
        if purchase_price_value is not None else 0.0
    )
    total_initial_cash = down_payment + acquisition_costs + renovation_cost
    total_rent = receipts_for_net_worth * months
    total_opex = opex_for_net_worth * months
    bridge = (
        legacy_cash_flow_bridge
        + total_principal / months
        - monthly_sinking_fund
        - sum(legacy_tax) / months
        - monthly_capex
    )

    return {
        "months": months,
        "tax_model": tax_mode,
        "monthly_contract_rent": monthly_rent,
        "monthly_rent": monthly_rent,
        "monthly_expected_collected_rent": expected_collected_rent,
        "expected_collected_rent": expected_collected_rent,
        "monthly_operating_costs": monthly_operating_costs,
        "monthly_operating_costs_used": opex_for_net_worth,
        "monthly_vacancy_included": monthly_vacancy,
        "monthly_maintenance": monthly_maintenance,
        "monthly_sinking_fund": monthly_sinking_fund,
        "monthly_repairs_reserve": monthly_repairs_reserve,
        "monthly_other_operating_costs": monthly_other_operating_costs,
        "monthly_tax_deductible_operating_costs": non_vacancy_opex,
        "monthly_capex_amortisation": monthly_capex,
        "monthly_acquisition_and_renovation_allocation": monthly_capex,
        "monthly_acquisition_renovation_allocation": monthly_capex,
        "monthly_mortgage_payment": schedule["payment"],
        "average_monthly_mortgage_payment_5y": average_payment,
        "monthly_interest_average": total_interest / months,
        "average_monthly_interest_5y": total_interest / months,
        "average_monthly_principal_5y": total_principal / months,
        "monthly_tax_average": total_tax / months,
        "average_monthly_rental_tax_5y": total_tax / months,
        "monthly_interest_first_month": interest[0] if interest else 0.0,
        "yearly_rental_tax": year_tax_totals,
        "total_rent": total_rent,
        "total_interest": total_interest,
        "total_operating_costs": total_opex,
        "total_rental_tax": total_tax,
        "total_acquisition_costs": acquisition_costs,
        "total_renovation_cost": renovation_cost,
        "total_capex": capex,
        "total_net_worth_improvement": total_wealth,
        "cumulative_wealth_creation_5y": total_wealth,
        "average_monthly_net_worth_improvement": average_wealth,
        "average_monthly_wealth_creation_5y": average_wealth,
        "rounded_monthly_net_worth_improvement": round_ringgit(average_wealth),
        "recurring_after_tax_cash_flow": average_after_tax_cf,
        "total_after_tax_cash_flow": total_after_tax_cf,
        "total_principal_repaid_not_expensed": total_principal,
        "outstanding_loan_after_5y": max(schedule["balance_after"], 0.0),
        "wealth_creation_reconciliation_residual": abs(
            total_wealth - (total_after_tax_cf + total_principal - capex)
        ),
        "stress_after_tax_cash_flow": stress_average,
        "stress_annual_rate_pct": stress_rate,
        "acquisition_costs": acquisition_costs,
        "renovation_furnishing_costs": renovation_cost,
        "purchase_price": purchase_price_value,
        "down_payment": down_payment,
        "total_initial_cash_invested_including_renovation": total_initial_cash,
        "capital_efficiency_5y": (
            total_wealth / total_initial_cash if total_initial_cash > 0 else None
        ),
        # Legacy comparison, explicitly labelled.
        "legacy_average_monthly_net_worth_improvement": legacy_average,
        "legacy_total_rental_tax": sum(legacy_tax),
        "legacy_average_monthly_rental_tax_5y": sum(legacy_tax) / months,
        "legacy_year_tax_totals": legacy_year_tax,
        "legacy_monthly_cash_flow_bridge": legacy_cash_flow_bridge,
        "legacy_net_worth_improvement_bridge": bridge,
        "legacy_bridge_residual": abs(bridge_residual),
        "property_appreciation_percent": property_appreciation_percent,
        "annual_rate_pct": annual_rate_pct,
        "owner_marginal_tax_percent": owner_marginal_tax_percent,
        # Monthly series retained for audit/tests; not exported as CSV columns.
        "monthly_contract_rent_series": [monthly_rent] * months,
        "monthly_collected_rent_series": [receipts_for_net_worth] * months,
        "monthly_operating_costs_series": [opex_for_net_worth] * months,
        "monthly_interest_series": interest,
        "monthly_principal_series": principal,
        "monthly_payment_series": payments,
        "monthly_tax_series": monthly_tax,
        "monthly_after_tax_cash_flow_series": after_tax_cf,
        "monthly_wealth_creation_series": wealth_creation,
    }


__all__ = [
    "TAX_MODEL_EXPECTED",
    "TAX_MODEL_LEGACY",
    "TAX_MODELS",
    "round_ringgit",
    "estimate_five_year_net_worth",
]


if __name__ == "__main__":
    example = estimate_five_year_net_worth(
        monthly_rent=2_850,
        monthly_operating_costs=960,
        monthly_vacancy=237.4,
        loan_amount=540_000,
        annual_rate_pct=4.1,
        tenure_years=35,
        acquisition_costs=30_712,
        renovation_cost=27_000,
        owner_marginal_tax_percent=25,
        purchase_price=600_000,
        stress_annual_rate_pct=5.1,
    )
    print(
        "Average monthly wealth creation:",
        example["rounded_monthly_net_worth_improvement"],
        "RM",
    )
