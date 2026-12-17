#!/usr/bin/env python3
"""Segment-aware evidence-collection research queue (v3.1.2).

The queue is a diagnostic priority list, NOT a rental-yield ranking.  Every
component is built from observed evidence counts/validation states only; it
never uses yield, net-worth improvement, discount magnitude or any
provisional investment score.  A separate hypothetical required-rent
scenario is exported with an explicit "not an achievable rent" label.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Mapping

import analysis_columns
import loan as loan_mod
import net_worth as nw
import pg_common as pgb
import segments


QUEUE_COLUMNS = [
    "Research Priority",
    "Priority Rank",
    "Targeted Plan Rank",
    "Canonical Project ID",
    "Project Name",
    "Location",
    "Unit Segment",
    "Segment Key",
    "Observed Asking Price Range",
    "Median Observed Asking PSF",
    "Raw Advertisement Count",
    "Independent Sale Unit Count",
    "Data-Integrity-Valid Sale Units",
    "Supported Reference Count",
    "Dedicated Unrestricted Reference Count",
    "Transaction Reference Count",
    "Unrestricted Reference Count",
    "Unrestricted Reference Gap",
    "Compatible Rental Evidence Count",
    "Matched Detail Evidence Count",
    "Evidence Missing",
    "Next Required Action",
    "Evidence Readiness Score (35%)",
    "Independent Usable Sale-Unit Coverage Score (25%)",
    "Existing Compatible Evidence Availability Score (20%)",
    "Freshness and Identity Quality Score (15%)",
    "Acquisition-Budget Suitability Score (5%)",
    "Research Priority Component Notes",
    "Record Type",
    "Is Investment Ranking",
    "Is Investment Recommendation",
    "Observed Asking Price Low (RM)",
    "Observed Asking Price High (RM)",
    "Fresh Data-Integrity-Valid Sale Units",
    "Fresh Matched Detail Evidence Units",
    "Required Monthly Rent — Zero Recurring After-Tax Cash Flow",
    "Required Monthly Rent — Zero 5Y Avg. Monthly Wealth Creation",
    "Required-Rent Scenario Basis",
    "Required-Rent Scenario Is Not Achievable-Rent Estimate",
    "Required-Rent Scenario Inputs",
]

TARGETED_PLAN_COLUMNS = [
    "Plan Rank", "Canonical Project ID", "Project Name", "Location",
    "Unit Segment", "Segment Key", "Research Priority", "Evidence Missing",
    "Next Required Action", "Planned Detail Requests",
    "Planned Reference Requests", "Planned Rental Requests",
    "Planned Total Requests", "Request Budget Cap (per segment)",
    "Collection Scope", "Network Permission Required",
    "Release Status Until Completion", "Stop Rule",
]


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _unit_key(row: Mapping[str, Any]) -> str:
    return str(
        row.get("canonical_unit_id")
        or f"listing-{row.get('listing_id')}"
    )


def _identity_ok(row: Mapping[str, Any]) -> bool:
    status = str(row.get("project_identity_status") or "").upper()
    if status in {"UNRESOLVED", "AMBIGUOUS", "INVALID"}:
        return False
    canonical = str(row.get("canonical_project_id") or "")
    if not canonical or canonical.startswith("source::"):
        return False
    return not canonical.startswith("unknown::") and not canonical.endswith("::unknown")


def _percentage(numerator: float, denominator: float) -> float:
    if denominator <= 0:
        return 0.0
    return max(0.0, min(100.0, numerator / denominator * 100.0))


def _location(rows: list[Mapping[str, Any]]) -> str:
    areas = [str(r.get("area_name") or "").strip() for r in rows if r.get("area_name")]
    states = [
        str(r.get("geographic_state") or r.get("state") or "").strip().replace("_", " ")
        for r in rows if r.get("geographic_state") or r.get("state")
    ]
    area = Counter(areas).most_common(1)[0][0] if areas else ""
    state = Counter(states).most_common(1)[0][0] if states else ""
    return f"{area}, {state}" if area and state else (area or state)


def _supported_reference_units(rows: list[Mapping[str, Any]]) -> set[str]:
    return {
        _unit_key(row) for row in rows
        if str(row.get("price_reference_status") or "").upper() == "SUPPORTED"
    }


def _dedicated_unrestricted_reference_units(rows: list[Mapping[str, Any]]) -> set[str]:
    """Units whose independent reference pool includes dedicated unrestricted asking."""
    out: set[str] = set()
    for row in rows:
        if str(row.get("price_reference_status") or "").upper() != "SUPPORTED":
            continue
        if str(row.get("reference_evidence_kind") or "").lower() == "transaction":
            continue
        dedicated = _num(row.get("reference_source_dedicated_count")) or 0
        unrestricted = bool(row.get("reference_source_unrestricted_coverage"))
        if dedicated > 0 or unrestricted:
            out.add(_unit_key(row))
    return out


def _transaction_reference_units(rows: list[Mapping[str, Any]]) -> set[str]:
    """Units backed by an actual (retained) transaction reference population."""
    out: set[str] = set()
    for row in rows:
        if str(row.get("price_reference_status") or "").upper() != "SUPPORTED":
            continue
        transactions = _num(row.get("reference_source_transaction_count")) or 0
        if str(row.get("reference_evidence_kind") or "").lower() == "transaction" or transactions > 0:
            out.add(_unit_key(row))
    return out


def _compatible_rental_units(rows: list[Mapping[str, Any]]) -> set[str]:
    out: set[str] = set()
    for row in rows:
        raw = row.get("matched_rent_unit_ids") or []
        if isinstance(raw, (list, tuple, set)):
            values = list(raw)
        else:
            values = str(raw).split(";")
        for value in values:
            item = str(value).strip()
            if item and item.lower() != "none":
                out.add(item)
    return out


def _matched_detail_units(rows: list[Mapping[str, Any]]) -> set[str]:
    return {
        _unit_key(row) for row in rows
        if bool(row.get("detail_fields_matched"))
    }


def _fresh_matched_detail_units(rows: list[Mapping[str, Any]]) -> set[str]:
    return {
        _unit_key(row) for row in rows
        if bool(row.get("detail_fields_matched"))
        and str(row.get("verification_freshness_status") or "").upper() == "ACTIVE"
    }


def _fresh_units(rows: list[Mapping[str, Any]]) -> set[str]:
    out: set[str] = set()
    for row in rows:
        age = _num(row.get("sale_observation_age_days"))
        if age is not None and age >= 0:
            out.add(_unit_key(row))
    return out


def _evidence_readiness(rows: list[Mapping[str, Any]]) -> tuple[float, dict[str, float]]:
    units: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        units[_unit_key(row)].append(row)
    total = len(units)
    if not total:
        return 0.0, {}

    def any_for(predicate) -> int:
        return sum(
            1 for group in units.values() if any(predicate(row) for row in group)
        )

    parts = {
        "identity_supported": _percentage(any_for(_identity_ok), total),
        "price_semantics_supported": _percentage(any_for(
            lambda r: str(r.get("price_semantic_status") or "").upper() == "SUPPORTED"
        ), total),
        "area_unit_validated": _percentage(any_for(
            lambda r: str(r.get("area_unit_status") or "").lower()
            in {"sqft", "sqm_converted", "converted_sqm"}
        ), total),
        "transaction_type_confirmed": _percentage(any_for(
            lambda r: str(r.get("transaction_type") or "").upper()
            in {"SUBSALE", "NEW_LAUNCH"}
        ), total),
        "parser_provenance_retained": _percentage(any_for(
            lambda r: bool(r.get("parser_version"))
            and bool(r.get("source_payload_hash"))
        ), total),
    }
    return sum(parts.values()) / len(parts), parts


def _asking_values(rows: list[Mapping[str, Any]]) -> tuple[list[float], list[float]]:
    prices: list[float] = []
    psfs: list[float] = []
    for row in rows:
        price = _num(row.get("price"))
        area = _num(row.get("area_sqft"))
        if price is not None and price > 0:
            prices.append(price)
        if price is not None and price > 0 and area is not None and area > 0:
            psfs.append(price / area)
    return prices, psfs


def _maintenance_psf(property_type: str, config: Mapping[str, Any]) -> float:
    costs_cfg = config.get("costs", {})
    mapping = costs_cfg.get("maintenance_fee_psf_by_type") or {}
    if property_type:
        for key, value in mapping.items():
            if str(key).lower() == str(property_type).lower():
                return float(value)
    return float(costs_cfg.get("maintenance_fee_default_psf", 0.35))


def _scenario_result(
    price: float, area_sqft: float, property_type: str, monthly_rent: float,
    config: Mapping[str, Any],
) -> tuple[float, float] | None:
    """Run the existing validated financial model for a hypothetical rent."""
    if price <= 0 or area_sqft <= 0 or monthly_rent < 0:
        return None
    loan_cfg = config.get("loan", {})
    costs_cfg = config.get("costs", {})
    acquisition_cfg = config.get("acquisition", {})
    networth_cfg = config.get("net_worth_5y", {})
    sinking_pct = float(
        networth_cfg.get("sinking_fund_percent_of_maintenance", 10.0)
    )
    renovation_psf = float(networth_cfg.get("renovation_cost_per_sqft", 30.0))
    try:
        cash = loan_mod.net_monthly_cash_flow(
            monthly_rent=monthly_rent,
            purchase_price=price,
            down_payment_pct=float(loan_cfg.get("down_payment_percent", 10)),
            annual_rate_pct=float(loan_cfg.get("interest_rate_percent", 4.1)),
            tenure_years=int(loan_cfg.get("tenure_years", 35)),
            area_sqft=area_sqft,
            maintenance_psf=_maintenance_psf(property_type, config),
            repairs_pct=float(costs_cfg.get("repairs_buffer_percent", 5.0)),
            vacancy_pct=float(costs_cfg.get("vacancy_buffer_percent", 8.33)),
            tax_insurance_monthly=float(
                costs_cfg.get("tax_insurance_monthly", 150.0)
            ),
            agent_fee_pct=float(costs_cfg.get("agent_fee_percent", 0.0)),
            tenant_placement_months_per_year=float(
                costs_cfg.get("tenant_placement_months_per_year", 0.0)
            ),
            stress_annual_rate_pct=float(
                loan_cfg.get("stress_interest_rate_percent", 5.1)
            ),
            acquisition_config=acquisition_cfg,
            sinking_fund_percent_of_maintenance=sinking_pct,
            renovation_cost=area_sqft * renovation_psf,
        )
        result = nw.estimate_five_year_net_worth(
            monthly_rent=monthly_rent,
            monthly_operating_costs=float(cash["monthly_operating_costs"]),
            monthly_vacancy=float(cash["monthly_vacancy"]),
            loan_amount=float(cash["loan_amount"]),
            annual_rate_pct=float(cash["interest_rate_pct"]),
            tenure_years=int(loan_cfg.get("tenure_years", 35)),
            acquisition_costs=float(cash["total_acquisition_costs"]),
            renovation_cost=area_sqft * renovation_psf,
            owner_marginal_tax_percent=float(
                networth_cfg.get("owner_marginal_tax_percent", 25.0)
            ),
            months=int(networth_cfg.get("months", 60)),
            tax_model=str(
                networth_cfg.get(
                    "tax_model", nw.TAX_MODEL_EXPECTED,
                )
            ),
            property_appreciation_percent=float(
                networth_cfg.get("property_appreciation_percent", 0.0)
            ),
            stress_annual_rate_pct=float(
                loan_cfg.get("stress_interest_rate_percent", 5.1)
            ),
            purchase_price=price,
            monthly_maintenance=float(cash["monthly_maintenance"]),
            monthly_sinking_fund=float(cash.get("monthly_sinking_fund", 0.0)),
            monthly_repairs_reserve=float(cash.get("monthly_repairs", 0.0)),
            monthly_other_operating_costs=float(
                cash.get("monthly_tax_insurance", 0.0)
                + cash.get("monthly_agent_fee", 0.0)
                + cash.get("monthly_tenant_placement", 0.0)
            ),
        )
    except (ValueError, TypeError):
        return None
    return (
        float(result["recurring_after_tax_cash_flow"]),
        float(result["average_monthly_wealth_creation_5y"]),
    )


def required_monthly_rent(
    price: float, area_sqft: float, property_type: str,
    config: Mapping[str, Any], *, target: str,
) -> float | None:
    """Hypothetical required rent for a zero-cashflow / zero-wealth scenario.

    This is a mathematical break-even scenario using the existing configured
    financial model.  It is not an achievable-rent estimate and is never used
    for an investment yield, score or ranking.
    """
    if target not in {"zero_recurring_after_tax_cash_flow", "zero_5y_wealth_creation"}:
        raise ValueError("unknown required-rent target")
    if price <= 0 or area_sqft <= 0:
        return None

    def value(rent: float) -> float | None:
        outcome = _scenario_result(
            price, area_sqft, property_type, rent, config,
        )
        if outcome is None:
            return None
        return outcome[0] if target == "zero_recurring_after_tax_cash_flow" else outcome[1]

    low = 0.0
    high = max(20_000.0, price * 0.05)
    low_value = value(low)
    high_value = value(high)
    if low_value is None or high_value is None:
        return None
    while high_value < 0 and high < 1_000_000:
        high *= 2.0
        high_value = value(high)
        if high_value is None:
            return None
    if low_value > 0 or high_value < 0:
        return None
    for _ in range(90):
        mid = (low + high) / 2.0
        mid_value = value(mid)
        if mid_value is None:
            return None
        if mid_value < 0:
            low = mid
        else:
            high = mid
    return round((low + high) / 2.0, 2)


def _evidence_missing(
    *, total_units: int, valid_units: int, supported_reference_units: int,
    unrestricted_reference_units: int,
    compatible_rent_units: int, matched_detail_units: int, min_units: int,
    min_rentals: int, min_unit_rent_comps: int,
) -> str:
    parts: list[str] = []
    if valid_units < min_units:
        parts.append(f"data-integrity-valid sale units {valid_units}/{min_units}")
    if compatible_rent_units < min_rentals:
        parts.append(
            f"compatible whole-unit monthly rental units {compatible_rent_units}/{min_rentals}"
        )
    if supported_reference_units < min_units:
        parts.append(
            f"units with supported independent price reference "
            f"{supported_reference_units}/{min_units}"
        )
    if unrestricted_reference_units < min_units:
        parts.append(
            "units with dedicated unrestricted asking-price or actual "
            f"transaction reference {unrestricted_reference_units}/{min_units}"
        )
    if matched_detail_units < min_units:
        parts.append(
            f"units with mandatory detail evidence {matched_detail_units}/{min_units}"
        )
    if total_units < min_units:
        parts.append(f"independent observed sale units {total_units}/{min_units}")
    return "; ".join(parts) or "no missing evidence in the collection-only checklist"


def _next_action(
    *, compatible_rent_units: int, supported_reference_units: int,
    unrestricted_reference_units: int,
    matched_detail_units: int, valid_units: int, total_units: int,
    min_units: int, min_rentals: int, row_count: int,
) -> str:
    actions: list[str] = []
    if compatible_rent_units < min_rentals:
        actions.append(
            f"collect {max(0, min_rentals - compatible_rent_units)} more independent "
            "compatible whole-unit explicit-monthly rental observation(s) for this segment"
        )
    if unrestricted_reference_units < min_units:
        actions.append(
            f"collect {max(0, min_units - unrestricted_reference_units)} more unit-level "
            "dedicated unrestricted asking-price reference(s) or actual transaction "
            "evidence; acquisition-budget-filtered references do not close this gap"
        )
    if matched_detail_units < min_units:
        actions.append(
            f"fetch and validate mandatory detail evidence for "
            f"{max(0, min_units - matched_detail_units)} sale unit(s)"
        )
    if valid_units < min_units:
        actions.append(
            f"resolve sale data integrity for {max(0, min_units - valid_units)} unit(s); "
            "do not rescrape already-valid sale records"
        )
    if total_units < min_units:
        actions.append(
            f"acquire {max(0, min_units - total_units)} more independent sale unit(s) "
            "for this segment within the acquisition budget"
        )
    return " | ".join(actions) or "monitor; no collection action required"


def build_research_queue(
    all_rows: list[dict[str, Any]], config: Mapping[str, Any],
    *, now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Build one queue row per canonical project/segment with observed ads."""
    thresholds = config.get("project_ranking", {}).get("thresholds", {})
    min_units = int(thresholds.get("min_credible_sale_units", 5))
    min_rentals = int(thresholds.get("min_rental_comparables", 5))
    min_unit_rent_comps = int(
        config.get("rent_matching", {}).get("min_medium_confidence_comps", 3)
    )
    max_sale_age = float(config.get("data_quality", {}).get("max_sale_age_days", 30))
    min_price = float(config.get("scraper", {}).get("min_price", 100_000))
    max_price = float(config.get("scraper", {}).get("max_price", 1_000_000))
    weights = config.get("research_queue", {}).get("weights", {})
    target_count = int(config.get("research_queue", {}).get("target_segment_count", 20))
    minimum_ads = int(config.get("research_queue", {}).get("minimum_advertisements", 1))
    request_budget = int(config.get("research_queue", {}).get("request_budget_per_segment", 8))
    max_detail = int(config.get("research_queue", {}).get("max_detail_pages_per_segment", 5))

    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    excluded_marketing = 0
    excluded_unresolved = 0
    for row in all_rows:
        project_name = str(row.get("project_name") or "")
        if pgb.is_marketing_title(project_name):
            excluded_marketing += 1
            continue
        if not _identity_ok(row):
            excluded_unresolved += 1
            continue
        if row.get("project_rank_eligible") or row.get("investment_data_eligible"):
            # Qualified investments are not research candidates.
            continue
        canonical = str(row.get("canonical_project_id") or "")
        segment = segments.segment_definition(row, config)
        if not canonical or not segment.get("valid"):
            continue
        groups[(canonical, str(segment["segment_key"]))].append(row)

    queue: list[dict[str, Any]] = []
    for (canonical, segment_key), rows in groups.items():
        if len(rows) < minimum_ads:
            continue
        units = {_unit_key(row) for row in rows}
        total_units = len(units)
        valid_units = {
            _unit_key(row) for row in rows if bool(row.get("data_integrity_valid"))
        }
        fresh_units = _fresh_units(rows)
        identity_units = {_unit_key(row) for row in rows if _identity_ok(row)}
        supported_ref = _supported_reference_units(rows)
        dedicated_unrestricted_ref = _dedicated_unrestricted_reference_units(rows)
        transaction_ref = _transaction_reference_units(rows)
        unrestricted_ref = dedicated_unrestricted_ref | transaction_ref
        compatible_rent = _compatible_rental_units(rows)
        detail_units = _matched_detail_units(rows)
        fresh_detail_units = _fresh_matched_detail_units(rows)
        prices, psfs = _asking_values(rows)
        valid_prices = [
            _num(row.get("price")) for row in rows
            if bool(row.get("data_integrity_valid"))
            and _num(row.get("price")) is not None
        ]
        valid_prices = [float(x) for x in valid_prices if x is not None and x > 0]
        price_values = valid_prices or prices

        readiness, readiness_parts = _evidence_readiness(rows)
        coverage = _percentage(min(len(valid_units), min_units), min_units)
        compatible_score = 0.60 * _percentage(
            min(len(compatible_rent), min_rentals), min_rentals
        ) + 0.20 * _percentage(
            min(len(supported_ref), min_units), min_units
        ) + 0.20 * _percentage(
            min(len(detail_units), min_units), min_units
        )
        freshness_identity = 0.5 * _percentage(len(fresh_units), total_units) + 0.5 * _percentage(
            len(identity_units), total_units
        )
        budget_units = {
            _unit_key(row) for row in rows
            if _num(row.get("price")) is not None
            and min_price <= float(row.get("price")) <= max_price
        }
        budget_score = _percentage(len(budget_units), total_units)
        priority = (
            readiness * float(weights.get("evidence_readiness", 0.35))
            + coverage * float(weights.get("independent_usable_sale_unit_coverage", 0.25))
            + compatible_score * float(weights.get(
                "existing_compatible_evidence_availability", 0.20
            ))
            + freshness_identity * float(weights.get("freshness_identity_quality", 0.15))
            + budget_score * float(weights.get("acquisition_budget_suitability", 0.05))
        )

        representative = sorted(
            rows,
            key=lambda row: (
                -int(bool(row.get("data_integrity_valid"))),
                str(row.get("canonical_unit_id") or ""),
                str(row.get("listing_id") or ""),
            ),
        )[0]
        segment = segments.segment_definition(representative, config)
        median_price = (
            statistics.median(price_values) if price_values else None
        )
        median_area = statistics.median(
            [
                float(value) for value in (
                    _num(row.get("area_sqft")) for row in rows
                ) if value is not None and value > 0
            ]
        ) if any(_num(row.get("area_sqft")) for row in rows) else None
        property_type = str(representative.get("property_type") or "")
        required_cf = required_monthly_rent(
            float(median_price), float(median_area), property_type, config,
            target="zero_recurring_after_tax_cash_flow",
        ) if median_price and median_area else None
        required_wealth = required_monthly_rent(
            float(median_price), float(median_area), property_type, config,
            target="zero_5y_wealth_creation",
        ) if median_price and median_area else None
        evidence_missing = _evidence_missing(
            total_units=total_units, valid_units=len(valid_units),
            supported_reference_units=len(supported_ref),
            unrestricted_reference_units=len(unrestricted_ref),
            compatible_rent_units=len(compatible_rent),
            matched_detail_units=len(detail_units),
            min_units=min_units, min_rentals=min_rentals,
            min_unit_rent_comps=min_unit_rent_comps,
        )
        next_action = _next_action(
            compatible_rent_units=len(compatible_rent),
            supported_reference_units=len(supported_ref),
            unrestricted_reference_units=len(unrestricted_ref),
            matched_detail_units=len(detail_units),
            valid_units=len(valid_units), total_units=total_units,
            min_units=min_units, min_rentals=min_rentals,
            row_count=len(rows),
        )
        queue.append({
            "Research Priority": round(priority, 2),
            "Priority Rank": None,
            "Targeted Plan Rank": None,
            "Canonical Project ID": canonical,
            "Project Name": str(representative.get("project_name") or ""),
            "Location": _location(rows),
            "Unit Segment": segment.get("segment_label") or "",
            "Segment Key": segment_key,
            "Observed Asking Price Range": (
                f"RM {min(price_values):,.0f} – RM {max(price_values):,.0f}"
                if price_values else ""
            ),
            "Median Observed Asking PSF": round(statistics.median(psfs), 2) if psfs else None,
            "Raw Advertisement Count": len(rows),
            "Independent Sale Unit Count": total_units,
            "Data-Integrity-Valid Sale Units": len(valid_units),
            "Supported Reference Count": len(supported_ref),
            "Dedicated Unrestricted Reference Count": len(dedicated_unrestricted_ref),
            "Transaction Reference Count": len(transaction_ref),
            "Unrestricted Reference Count": len(unrestricted_ref),
            "Unrestricted Reference Gap": max(0, min_units - len(unrestricted_ref)),
            "Compatible Rental Evidence Count": len(compatible_rent),
            "Matched Detail Evidence Count": len(detail_units),
            "Evidence Missing": evidence_missing,
            "Next Required Action": next_action,
            "Evidence Readiness Score (35%)": round(readiness, 2),
            "Independent Usable Sale-Unit Coverage Score (25%)": round(coverage, 2),
            "Existing Compatible Evidence Availability Score (20%)": round(compatible_score, 2),
            "Freshness and Identity Quality Score (15%)": round(freshness_identity, 2),
            "Acquisition-Budget Suitability Score (5%)": round(budget_score, 2),
            "Research Priority Component Notes": (
                "evidence_readiness=" + ";".join(
                    f"{key}:{round(value, 2)}" for key, value in readiness_parts.items()
                )
                + f"; compatible_rent_units={len(compatible_rent)}; "
                f"supported_reference_units={len(supported_ref)}; "
                f"matched_detail_units={len(detail_units)}; "
                f"fresh_units={len(fresh_units)}/{total_units}; "
                f"identity_units={len(identity_units)}/{total_units}; "
                f"budget_units={len(budget_units)}/{total_units}"
            ),
            "Record Type": "RESEARCH_PRIORITY_DIAGNOSTIC_NOT_INVESTMENT_RANKING",
            "Is Investment Ranking": "no",
            "Is Investment Recommendation": "no",
            "Observed Asking Price Low (RM)": min(price_values) if price_values else None,
            "Observed Asking Price High (RM)": max(price_values) if price_values else None,
            "Fresh Data-Integrity-Valid Sale Units": len(
                {_unit_key(row) for row in rows
                 if bool(row.get("data_integrity_valid"))
                 and _unit_key(row) in fresh_units}
            ),
            "Fresh Matched Detail Evidence Units": len(fresh_detail_units),
            "Required Monthly Rent — Zero Recurring After-Tax Cash Flow": required_cf,
            "Required Monthly Rent — Zero 5Y Avg. Monthly Wealth Creation": required_wealth,
            "Required-Rent Scenario Basis": (
                "hypothetical break-even solution using the existing configured loan, "
                "acquisition-cost, tax, maintenance and vacancy model; inputs are the "
                "segment's median observed asking price and median observed floor area; "
                "this is not an achievable-rent estimate and is excluded from any "
                "investment yield, score or ranking"
            ),
            "Required-Rent Scenario Is Not Achievable-Rent Estimate": "yes",
            "Required-Rent Scenario Inputs": (
                f"asking_price={round(float(median_price), 2) if median_price else ''}; "
                f"area_sqft={round(float(median_area), 2) if median_area else ''}; "
                f"bedrooms={segment.get('bedrooms', '')}; "
                f"property_type={property_type or ''}"
            ),
            "_planning": {
                "detail_gap": max(0, min_units - len(detail_units)),
                "rental_gap": max(0, min_rentals - len(compatible_rent)),
                "reference_gap": max(0, min_units - len(unrestricted_ref)),
                "request_budget_per_segment": request_budget,
                "max_detail_pages_per_segment": max_detail,
            },
        })

    queue.sort(key=lambda row: (
        -float(row["Research Priority"]),
        -float(row.get("Evidence Readiness Score (35%)") or 0),
        -int(row.get("Data-Integrity-Valid Sale Units") or 0),
        -int(row.get("Compatible Rental Evidence Count") or 0),
        -int(row.get("Matched Detail Evidence Count") or 0),
        str(row.get("Canonical Project ID") or ""),
        str(row.get("Segment Key") or ""),
    ))
    for index, row in enumerate(queue, 1):
        row["Priority Rank"] = index
    for index, row in enumerate(queue[:max(0, target_count)], 1):
        row["Targeted Plan Rank"] = index
    return queue


def build_targeted_collection_plan(
    queue: list[dict[str, Any]], config: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Bound the top queue rows into a request-budgeted evidence collection plan."""
    plan: list[dict[str, Any]] = []
    for row in queue:
        rank = row.get("Targeted Plan Rank")
        if not rank:
            continue
        planning = row.get("_planning") or {}
        budget = int(planning.get("request_budget_per_segment") or 8)
        rental_requests = min(
            2 if int(planning.get("rental_gap") or 0) else 0, budget,
        )
        remaining = max(0, budget - rental_requests)
        reference_requests = min(
            2 if int(planning.get("reference_gap") or 0) else 0, remaining,
        )
        remaining -= reference_requests
        detail_requests = min(
            int(planning.get("detail_gap") or 0),
            int(planning.get("max_detail_pages_per_segment") or 5),
            remaining,
        )
        plan.append({
            "Plan Rank": rank,
            "Canonical Project ID": row.get("Canonical Project ID"),
            "Project Name": row.get("Project Name"),
            "Location": row.get("Location"),
            "Unit Segment": row.get("Unit Segment"),
            "Segment Key": row.get("Segment Key"),
            "Research Priority": row.get("Research Priority"),
            "Evidence Missing": row.get("Evidence Missing"),
            "Next Required Action": row.get("Next Required Action"),
            "Planned Detail Requests": detail_requests,
            "Planned Reference Requests": reference_requests,
            "Planned Rental Requests": rental_requests,
            "Planned Total Requests": detail_requests + reference_requests + rental_requests,
            "Request Budget Cap (per segment)": budget,
            "Collection Scope": "ONE_CANONICAL_SEGMENT_ONLY",
            "Network Permission Required": "yes",
            "Release Status Until Completion": "FULL_REFRESH_PARTIAL",
            "Stop Rule": "stop on a blocking access response (shared breaker trips after 3 consecutive HTTP 403 responses) and on budget exhaustion",
        })
    return plan


def queue_summary(queue: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "queue_rows": len(queue),
        "targeted_plan_rows": sum(1 for row in queue if row.get("Targeted Plan Rank")),
        "top_priority": float(queue[0]["Research Priority"]) if queue else None,
        "top_canonical_project_id": queue[0].get("Canonical Project ID") if queue else None,
        "record_type": "RESEARCH_PRIORITY_DIAGNOSTIC_NOT_INVESTMENT_RANKING",
        "qualified_investment_rows": 0,
    }


__all__ = [
    "QUEUE_COLUMNS",
    "TARGETED_PLAN_COLUMNS",
    "build_research_queue",
    "build_targeted_collection_plan",
    "required_monthly_rent",
    "queue_summary",
]
