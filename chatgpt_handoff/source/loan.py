#!/usr/bin/env python3
"""Loan, acquisition-cost and cash-flow calculations for Malaysian property.

Conventions used by this project (all rates are annual percentages):

* Gross yield      = annual rent / purchase price
* Net yield        = net operating income (NOI) / purchase price
                     NOI excludes debt service and acquisition costs.
* Cash-on-cash     = annual net cash flow after debt service / cash invested
                     Cash invested = down payment + transaction costs.
* Cash flow        = rent - operating costs - loan repayment

The previous version divided "net cash flow after loan repayment" by the down
payment and called it "net yield". That produced nonsensical figures such as
60%+ "net yields" because mortgage principal was deducted before taking the
ratio and the denominator excluded transaction costs.
"""

from __future__ import annotations

from typing import Any, Mapping


# ---------------------------------------------------------------------------
# Loan maths
# ---------------------------------------------------------------------------

def monthly_repayment(principal: float, annual_rate_pct: float, tenure_years: int) -> float:
    """Standard amortising monthly instalment (principal + interest).

    A 0% rate is valid (interest-free financing); it returns principal / months.
    Negative rates or tenures are rejected.
    """
    if principal <= 0:
        return 0.0
    if tenure_years <= 0:
        raise ValueError("tenure_years must be positive")
    if annual_rate_pct < 0:
        raise ValueError("annual_rate_pct cannot be negative")

    num_payments = tenure_years * 12
    if annual_rate_pct == 0:
        return principal / num_payments

    monthly_rate = annual_rate_pct / 100.0 / 12.0
    compound = (1.0 + monthly_rate) ** num_payments
    return principal * (monthly_rate * compound) / (compound - 1.0)


def total_interest(principal: float, annual_rate_pct: float, tenure_years: int) -> float:
    """Total interest paid over the full tenure."""
    if principal <= 0:
        return 0.0
    return (monthly_repayment(principal, annual_rate_pct, tenure_years)
            * tenure_years * 12.0) - principal


def first_year_interest(principal: float, annual_rate_pct: float, tenure_years: int) -> float:
    """Interest portion of the first twelve instalments.

    Useful for tax estimates (Malaysian landlords can generally deduct loan
    interest, not principal, against rental income).
    """
    if principal <= 0:
        return 0.0
    monthly = monthly_repayment(principal, annual_rate_pct, tenure_years)
    if monthly <= 0:
        return 0.0
    monthly_rate = annual_rate_pct / 100.0 / 12.0
    balance = principal
    interest = 0.0
    for _ in range(12):
        month_interest = balance * monthly_rate
        interest += month_interest
        balance -= monthly - month_interest
    return max(interest, 0.0)


# ---------------------------------------------------------------------------
# Malaysian transaction costs (estimates)
# ---------------------------------------------------------------------------

# Transfer (MOT) duty for Malaysian citizens / PRs. Progressive tiers.
_TRANSFER_BANDS = (
    (100_000.0, 0.01),
    (400_000.0, 0.02),
    (500_000.0, 0.03),
    (float("inf"), 0.04),
)


def transfer_stamp_duty(property_price: float) -> float:
    """Standard tiered MOT stamp duty for a Malaysian citizen/PR buyer.

    First RM100k 1%, next RM400k 2%, next RM500k 3%, excess 4%.
    First-home exemptions are deliberately not assumed (they depend on the
    buyer's eligibility and are not available to every investor).
    """
    if property_price <= 0:
        return 0.0
    duty = 0.0
    remaining = property_price
    for band_amount, rate in _TRANSFER_BANDS:
        taxable = min(remaining, band_amount)
        if taxable <= 0:
            break
        duty += taxable * rate
        remaining -= taxable
        if remaining <= 0:
            break
    return duty


def loan_stamp_duty(loan_amount: float, rate_pct: float = 0.5) -> float:
    """Stamp duty on the loan agreement (commonly 0.5% of the loan)."""
    if loan_amount <= 0:
        return 0.0
    return loan_amount * rate_pct / 100.0


def legal_fee(amount: float, sst_pct: float = 8.0, minimum_fee: float = 500.0) -> float:
    """Estimated SRO 2023 scale legal fee incl. SST.

    Scale: 1.25% of the first RM500,000 and 1.0% of the balance, with a
    minimum fee. The same scale is used as a conservative estimate for both
    the SPA/transfer and the loan agreement. Law firms may discount up to 25%;
    this model does not assume a discount.
    """
    if amount <= 0:
        return 0.0
    fee = 0.0125 * min(amount, 500_000.0)
    if amount > 500_000.0:
        fee += 0.01 * (amount - 500_000.0)
    fee = max(fee, minimum_fee)
    return fee * (1.0 + sst_pct / 100.0)


def acquisition_costs(
    purchase_price: float,
    loan_amount: float,
    config: Mapping[str, Any] | None = None,
) -> dict[str, float]:
    """Estimate cash transaction costs to add to the down payment.

    Config keys are read from the ``acquisition`` mapping. Unspecified values
    use current statutory/typical assumptions. Brokerage, renovation and
    furnishing are intentionally excluded; they are property-specific.
    """
    cfg = config or {}
    loan_duty_rate = float(cfg.get("loan_stamp_duty_percent", 0.5))
    sst = float(cfg.get("legal_fee_sst_percent", 8.0))
    valuation = float(cfg.get("valuation_fee", 1_000.0))
    misc = float(cfg.get("misc_fees", 0.0))

    duty = transfer_stamp_duty(purchase_price)
    loan_duty = loan_stamp_duty(loan_amount, loan_duty_rate)
    spa_legal = legal_fee(purchase_price, sst)
    loan_legal = legal_fee(loan_amount, sst) if loan_amount > 0 else 0.0

    total = duty + loan_duty + spa_legal + loan_legal + valuation + misc
    return {
        "transfer_stamp_duty": round(duty, 2),
        "loan_stamp_duty": round(loan_duty, 2),
        "spa_legal_fee": round(spa_legal, 2),
        "loan_legal_fee": round(loan_legal, 2),
        "valuation_fee": round(valuation, 2),
        "misc_acquisition_fees": round(misc, 2),
        "total_acquisition_costs": round(total, 2),
    }


# ---------------------------------------------------------------------------
# Full monthly cash-flow model
# ---------------------------------------------------------------------------

def net_monthly_cash_flow(
    monthly_rent: float,
    purchase_price: float,
    down_payment_pct: float,
    annual_rate_pct: float,
    tenure_years: int,
    area_sqft: float,
    maintenance_psf: float,
    repairs_pct: float,
    vacancy_pct: float,
    tax_insurance_monthly: float,
    agent_fee_pct: float,
    *,
    tenant_placement_months_per_year: float = 0.0,
    stress_annual_rate_pct: float | None = None,
    acquisition_config: Mapping[str, Any] | None = None,
    first_year_interest_out: bool = False,
    sinking_fund_percent_of_maintenance: float = 0.0,
    renovation_cost: float = 0.0,
) -> dict[str, Any]:
    """Calculate operating metrics, financing cash flow and stress cash flow.

    ``monthly_rent`` should be the conservative rent estimate after any
    asking-to-achieved haircut applied by the caller.
    """
    if purchase_price <= 0:
        raise ValueError("purchase_price must be positive")
    if monthly_rent < 0:
        raise ValueError("monthly_rent cannot be negative")
    sinking_pct = float(sinking_fund_percent_of_maintenance or 0.0)
    renovation_cost = float(renovation_cost or 0.0)
    if sinking_pct < 0 or sinking_pct > 100:
        raise ValueError("sinking_fund_percent_of_maintenance must be between 0 and 100")
    if renovation_cost < 0:
        raise ValueError("renovation_cost cannot be negative")

    down_pct = float(down_payment_pct)
    down_payment = purchase_price * down_pct / 100.0
    loan_amount = purchase_price - down_payment

    m_loan = monthly_repayment(loan_amount, annual_rate_pct, tenure_years)
    m_maint = area_sqft * maintenance_psf
    m_repairs = monthly_rent * repairs_pct / 100.0
    m_vacancy = monthly_rent * vacancy_pct / 100.0
    m_tax_ins = tax_insurance_monthly
    m_agent = monthly_rent * agent_fee_pct / 100.0
    m_tenant_place = monthly_rent * tenant_placement_months_per_year / 12.0
    m_sinking = m_maint * sinking_pct / 100.0

    monthly_opex_legacy = (
        m_maint + m_repairs + m_vacancy + m_tax_ins + m_agent + m_tenant_place
    )
    monthly_opex = monthly_opex_legacy + m_sinking
    total_outgoings = monthly_opex + m_loan
    net_cf = monthly_rent - total_outgoings
    monthly_noi = monthly_rent - monthly_opex
    net_cf_legacy = monthly_rent - (monthly_opex_legacy + m_loan)
    monthly_noi_legacy = monthly_rent - monthly_opex_legacy

    annual_rent = monthly_rent * 12.0
    annual_noi = monthly_noi * 12.0

    gross_yield = annual_rent / purchase_price * 100.0
    net_yield = annual_noi / purchase_price * 100.0 if purchase_price > 0 else 0.0

    acq = acquisition_costs(purchase_price, loan_amount, acquisition_config)
    cash_invested_legacy = down_payment + acq["total_acquisition_costs"]
    cash_invested = cash_invested_legacy + renovation_cost
    cash_on_cash = (net_cf * 12.0 / cash_invested * 100.0) if cash_invested > 0 else 0.0
    cash_on_cash_legacy = (
        net_cf_legacy * 12.0 / cash_invested_legacy * 100.0
        if cash_invested_legacy > 0 else 0.0
    )

    dscr = (monthly_noi / m_loan) if m_loan > 0 else None

    stress_rate = stress_annual_rate_pct if stress_annual_rate_pct is not None else annual_rate_pct
    stress_loan = monthly_repayment(loan_amount, stress_rate, tenure_years)
    stress_cf = monthly_rent - monthly_opex - stress_loan
    stress_dscr = (monthly_noi / stress_loan) if stress_loan > 0 else None

    result: dict[str, Any] = {
        "down_payment": round(down_payment, 2),
        "loan_amount": round(loan_amount, 2),
        "monthly_loan_repayment": round(m_loan, 2),
        "monthly_maintenance": round(m_maint, 2),
        "monthly_repairs": round(m_repairs, 2),
        "monthly_vacancy": round(m_vacancy, 2),
        "monthly_tax_insurance": round(m_tax_ins, 2),
        "monthly_agent_fee": round(m_agent, 2),
        "monthly_tenant_placement": round(m_tenant_place, 2),
        "monthly_sinking_fund": round(m_sinking, 2),
        "monthly_operating_costs_excluding_sinking": round(monthly_opex_legacy, 2),
        "monthly_operating_costs": round(monthly_opex, 2),
        "total_monthly_costs": round(total_outgoings, 2),
        # Legacy column semantics are preserved: this is the pre-tax cash flow
        # excluding the sinking-fund reserve.  The v3.1 after-tax recurring
        # cash flow is produced by net_worth.py on the same total-cost basis
        # as the net-worth identity.
        "net_monthly_cash_flow": round(net_cf_legacy, 2),
        "net_monthly_cash_flow_including_sinking": round(net_cf, 2),
        "net_monthly_cash_flow_excluding_sinking": round(net_cf_legacy, 2),
        "monthly_noi": round(monthly_noi, 2),
        "monthly_noi_excluding_sinking": round(monthly_noi_legacy, 2),
        "annual_rent": round(annual_rent, 2),
        "annual_noi": round(annual_noi, 2),
        "annual_noi_excluding_sinking": round(monthly_noi_legacy * 12.0, 2),
        "gross_yield_pct": round(gross_yield, 2),
        "net_yield_pct": round(net_yield, 2),
        "cash_on_cash_return_pct": round(cash_on_cash, 2),
        "cash_on_cash_return_pct_legacy": round(cash_on_cash_legacy, 2),
        "net_yield_pct_excluding_sinking": round(
            (monthly_noi_legacy * 12.0 / purchase_price * 100.0)
            if purchase_price > 0 else 0.0, 2,
        ),
        "dscr": round(dscr, 2) if dscr is not None else None,
        "interest_rate_pct": round(annual_rate_pct, 2),
        "stress_interest_rate_pct": round(stress_rate, 2),
        "stress_monthly_loan_repayment": round(stress_loan, 2),
        "stress_net_monthly_cash_flow": round(stress_cf, 2),
        "stress_dscr": round(stress_dscr, 2) if stress_dscr is not None else None,
        "cash_invested": round(cash_invested, 2),
        "cash_invested_excluding_renovation": round(cash_invested_legacy, 2),
        "renovation_cost": round(renovation_cost, 2),
        "monthly_operating_costs_includes_sinking": True,
    }
    result.update(acq)
    if first_year_interest_out:
        result["first_year_loan_interest"] = round(
            first_year_interest(loan_amount, annual_rate_pct, tenure_years), 2
        )
    return result


__all__ = [
    "monthly_repayment",
    "total_interest",
    "first_year_interest",
    "transfer_stamp_duty",
    "loan_stamp_duty",
    "legal_fee",
    "acquisition_costs",
    "net_monthly_cash_flow",
]


if __name__ == "__main__":
    example = net_monthly_cash_flow(
        monthly_rent=2800,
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
        stress_annual_rate_pct=5.1,
    )
    for key in (
        "monthly_loan_repayment",
        "monthly_operating_costs",
        "net_monthly_cash_flow",
        "gross_yield_pct",
        "net_yield_pct",
        "cash_on_cash_return_pct",
        "dscr",
        "stress_net_monthly_cash_flow",
        "cash_invested",
        "total_acquisition_costs",
    ):
        print(f"{key}: {example[key]}")
