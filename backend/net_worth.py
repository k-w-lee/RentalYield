#!/usr/bin/env python3
"""Five-year net-worth improvement estimate for a rented Malaysian property.

The requested definition deliberately differs from the monthly cash-flow
metric already in the CSV:

    net worth improvement = rent - loan interest - operating expenses
                            - rental income tax - amortised capex

It does **not** subtract loan principal or the down payment. Principal is an
equity conversion rather than a loss; the down payment is an asset swap.
Acquisition and renovation costs are spread over the 60-month period.

Assumptions that are configurable in config.yaml (net_worth_5y):
    * owner's marginal income-tax rate;
    * renovation/furnishing allowance per sq ft;
    * sinking fund as a percentage of maintenance;
    * 60-month analysis window;
    * base loan rate/tenure are the existing loan settings.

Tax simplification: tax is the owner's marginal rate on positive annual
taxable rental income after loan interest and eligible operating deductions.
Vacancy is an economic buffer, not a deductible expense. Rental losses are
ring-fenced (tax is floored at zero). Depreciation/capital allowances, other
income, joint-ownership splits and progressive-bracket interaction are not
modelled; use the owner's effective marginal rate for this approximation.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import loan as loan_mod


def round_ringgit(value: float) -> int:
    """Round a float to the nearest whole ringgit (half up)."""
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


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
) -> dict[str, Any]:
    """Return the average monthly net-worth improvement over ``months``.

    Parameters
    ----------
    monthly_rent:
        Conservative contract-rent estimate (after any asking-rent haircut).
    monthly_operating_costs:
        All recurring costs **including** vacancy, maintenance, sinking fund,
        repairs, assessment/quit rent/insurance, management and tenant
        placement. Loan repayment is not included.
    monthly_vacancy:
        The portion of operating costs that is a vacancy allowance. It is
        included in net worth but not in the tax deduction base because it is
        a foregone-income buffer, not a paid expense.
    loan_amount:
        Outstanding loan at purchase. Principal repayment is not an expense.
    acquisition_costs, renovation_cost:
        One-off cash costs spread straight-line over ``months``.
    """
    if months <= 0:
        raise ValueError("months must be positive")
    if monthly_rent < 0 or monthly_operating_costs < 0:
        raise ValueError("rent and operating costs cannot be negative")
    if monthly_vacancy < 0 or monthly_vacancy > monthly_operating_costs + 1e-9:
        raise ValueError("vacancy must be between zero and operating costs")
    if owner_marginal_tax_percent < 0 or owner_marginal_tax_percent > 100:
        raise ValueError("owner_marginal_tax_percent must be between 0 and 100")
    if loan_amount < 0 or acquisition_costs < 0 or renovation_cost < 0:
        raise ValueError("loan and capital costs cannot be negative")

    monthly_rate = annual_rate_pct / 100.0 / 12.0
    payment = (
        loan_mod.monthly_repayment(loan_amount, annual_rate_pct, tenure_years)
        if loan_amount > 0 else 0.0
    )
    loan_term_months = max(int(tenure_years) * 12, 0)

    # Reducing-balance schedule: only the interest slice enters net worth.
    balance = loan_amount
    interest_by_month: list[float] = []
    principal_by_month: list[float] = []
    for month_index in range(months):
        if balance <= 0 or month_index >= loan_term_months:
            interest_by_month.append(0.0)
            principal_by_month.append(0.0)
            continue
        interest = balance * monthly_rate
        principal = payment - interest
        if principal < 0:
            principal = 0.0
        if principal > balance:
            principal = balance
        balance -= principal
        interest_by_month.append(interest)
        principal_by_month.append(principal)

    deductible_opex_monthly = monthly_operating_costs - monthly_vacancy
    monthly_tax: list[float] = []
    year_tax_totals: list[float] = []

    # Tax is assessed in annual chunks. Allocate the annual tax evenly to the
    # months in that chunk; this keeps the 60-month average comparable.
    for chunk_start in range(0, months, 12):
        chunk_months = min(12, months - chunk_start)
        chunk_interest = sum(interest_by_month[chunk_start:chunk_start + chunk_months])
        taxable = (
            monthly_rent * chunk_months
            - chunk_interest
            - deductible_opex_monthly * chunk_months
        )
        annual_tax = max(taxable, 0.0) * owner_marginal_tax_percent / 100.0
        year_tax_totals.append(annual_tax)
        per_month = annual_tax / chunk_months if chunk_months else 0.0
        monthly_tax.extend([per_month] * chunk_months)

    capex = acquisition_costs + renovation_cost
    monthly_capex = capex / months
    monthly_net_worth = [
        monthly_rent
        - interest_by_month[index]
        - monthly_operating_costs
        - monthly_tax[index]
        - monthly_capex
        for index in range(months)
    ]

    total_rent = monthly_rent * months
    total_interest = sum(interest_by_month)
    total_opex = monthly_operating_costs * months
    total_tax = sum(monthly_tax)
    total_principal = sum(principal_by_month)
    total_net_worth = sum(monthly_net_worth)
    average = total_net_worth / months

    return {
        "months": months,
        "monthly_rent": monthly_rent,
        "monthly_operating_costs": monthly_operating_costs,
        "monthly_vacancy_included": monthly_vacancy,
        "monthly_tax_deductible_operating_costs": deductible_opex_monthly,
        "monthly_capex_amortisation": monthly_capex,
        "monthly_interest_average": total_interest / months,
        "monthly_tax_average": total_tax / months,
        "monthly_interest_first_month": interest_by_month[0] if interest_by_month else 0.0,
        "yearly_rental_tax": year_tax_totals,
        "total_rent": total_rent,
        "total_interest": total_interest,
        "total_operating_costs": total_opex,
        "total_rental_tax": total_tax,
        "total_acquisition_costs": acquisition_costs,
        "total_renovation_cost": renovation_cost,
        "total_capex": capex,
        "total_net_worth_improvement": total_net_worth,
        "total_principal_repaid_not_expensed": total_principal,
        "average_monthly_net_worth_improvement": average,
        "rounded_monthly_net_worth_improvement": round_ringgit(average),
        "annual_rate_pct": annual_rate_pct,
        "owner_marginal_tax_percent": owner_marginal_tax_percent,
    }


__all__ = [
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
    )
    print(
        "Average monthly net worth improvement:",
        example["rounded_monthly_net_worth_improvement"],
        "RM",
    )
