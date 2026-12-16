#!/usr/bin/env python3
"""Segment-first project aggregation for v3.1.

A project is not a single homogeneous investment.  Statistics are computed
first for a stable segment (canonical project + bedrooms + layout + property
class + fixed size band).  The project's Best Projects row reports its
strongest qualifying segment and the number of other qualifying segments; it
is never presented as the whole project's average economics.

Qualification
-------------
A sale unit enters qualified segment statistics only when the shared
evidence-qualification function says it is project-rank eligible: numeric and
semantic integrity, supported project identity, whole-unit sale price,
recent active materially matched detail evidence, MEDIUM/HIGH compatible rent
confidence, at least three independent compatible rentals, freshness and
gross-yield plausibility.  Agent/source concentration is applied *before* the
final sample-size test.  Negative-return but data-qualified units remain in
the sample; profitability gates are applied afterwards.
"""

from __future__ import annotations

import json
import math
import statistics
from collections import Counter
from datetime import datetime
from typing import Any, Iterable, Mapping

import config_validation
import evidence as evidence_mod
import reference_engine
import score as score_mod
import segments

# Backward-compatible columns plus v3.1 traceability columns.
PROJECT_COLUMNS = [
    "Rank",
    "Project Name",
    "Location",
    "Build Year",
    "Tenure",
    "Typical Purchase Price",
    "Median PSF",
    "Median Monthly Rent",
    "Median Gross Yield (%)",
    "Median Net Monthly Cash Flow",
    "Median Net Yield (%)",
    "Median Cash-on-Cash ROI (%)",
    "Median Monthly Net Worth Improvement (First 5 Years)",
    "25th Percentile Net Worth Improvement",
    "Positive Net Worth Improvement Rate (%)",
    "Stress Cash Flow",
    "Unique Credible Sale Units",
    "Units Used for Medians",
    "Unique Rental Comparables",
    "Independent Agent Count",
    "Historical Months Observed",
    "Historical Consistency Score",
    "Suspicious Listing Rate (%)",
    "Project Credibility Score",
    "Project Investment Score",
    "Ranking Confidence",
    "Best Credible Listing URL",
    "Last Refreshed",
    # v3.1 visible/traceable fields.
    "Ranking Category",
    "Ranking Status",
    "Ranking Basis",
    "Qualification Reasons",
    "Best Qualified Unit Segment",
    "Other Qualifying Segments",
    "Segment Key",
    "Segment Label",
    "Layout Type",
    "Property Type",
    "Size Band",
    "Typical Asking Price",
    "Median Asking PSF",
    "Estimated Monthly Rent",
    "After-Tax Monthly Cash Flow",
    "5Y Avg. Monthly Wealth Creation",
    "5Y Capital Efficiency (x)",
    "Lower-Quartile Wealth Creation",
    "Positive Wealth Creation Rate",
    "Net Yield",
    "Stress Cash Flow",
    "Initial Cash Required",
    "Unique Qualified Sale Units",
    "Unique Compatible Rental Units",
    "Evidence Confidence",
    "Historical Months",
    "Investment Score",
    "Representative Listing URL",
    "Evidence As Of",
    "Median Stress DSCR",
    "Active Detail Confirmed Units",
    "Known Agent Count",
    "Max Agent Sample Share",
    "Inactive Count",
    "Inactive Denominator",
    "Inactive Rate (%)",
    "Unchecked Count",
    "Unchecked Denominator",
    "Unchecked Rate (%)",
    "Verification Failure Count",
    "Verification Failure Denominator",
    "Verification Failure Rate (%)",
    "Suspicious Count",
    "Suspicious Denominator",
    "Suspicious Rate (%)",
    "Confirmed Invalid Count",
    "Confirmed Invalid Denominator",
    "Confirmed Invalid Rate (%)",
    "Included Sale Listing IDs",
    "Excluded Sale Listing IDs",
    "Excluded Sale Reasons",
    "Compatible Rental Listing IDs",
    "Price Reference Evidence IDs",
    "Tax Model",
    "Rent Haircut (%)",
    "Financial Model Version",
    "Configuration Hash",
]

BEST_PROJECT_VISIBLE_COLUMNS = [
    "Rank",
    "Project Name",
    "Location",
    "Best Qualified Unit Segment",
    "Typical Asking Price",
    "Median Asking PSF",
    "Estimated Monthly Rent",
    "After-Tax Monthly Cash Flow",
    "5Y Avg. Monthly Wealth Creation",
    "5Y Capital Efficiency (x)",
    "Lower-Quartile Wealth Creation",
    "Positive Wealth Creation Rate",
    "Net Yield",
    "Stress Cash Flow",
    "Initial Cash Required",
    "Unique Qualified Sale Units",
    "Unique Compatible Rental Units",
    "Evidence Confidence",
    "Historical Months",
    "Investment Score",
    "Representative Listing URL",
    "Evidence As Of",
]

SEGMENT_COLUMNS = ["Segment Rank"] + PROJECT_COLUMNS

_CONFIDENCE_RANK = {
    "none": 0, "indicative": 1, "low": 2, "medium": 3, "high": 4,
}


def _float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _list_value(value: Any) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value if str(item)]
    return [item.strip() for item in str(value).split(";") if item.strip()]


def _median_raw(values: Iterable[Any]) -> float | None:
    clean = [_float(v) for v in values]
    clean = [v for v in clean if v is not None]
    return statistics.median(clean) if clean else None


def _median(values: Iterable[Any]) -> float | None:
    value = _median_raw(values)
    return round(value, 2) if value is not None else None


def _quantile_raw(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return ordered[lo]
    weight = pos - lo
    return ordered[lo] * (1 - weight) + ordered[hi] * weight


def _quantile(values: list[float], q: float) -> float | None:
    value = _quantile_raw(values, q)
    return round(value, 2) if value is not None else None


def _mode(values: Iterable[Any]) -> Any:
    clean = [v for v in values if v not in (None, "")]
    if not clean:
        return ""
    return Counter(clean).most_common(1)[0][0]


def _is_risk_high(row: Mapping[str, Any]) -> bool:
    return (
        row.get("credibility_eligible") != "yes"
        or str(row.get("risk_level") or "").upper() in {"HIGH", "CRITICAL"}
    )


def _agent_key(row: Mapping[str, Any]) -> str:
    agent = str(
        row.get("agent_identifier") or row.get("listing_agent") or ""
    ).strip()
    if not agent or agent.lower() in {"unknown", "none", "n/a"}:
        return "UNKNOWN"
    return agent


def _known_agent(row: Mapping[str, Any]) -> bool:
    return _agent_key(row) != "UNKNOWN"


def _is_qualified_unit(row: Mapping[str, Any], config: Mapping[str, Any]) -> bool:
    if "project_rank_eligible" in row:
        return bool(row.get("project_rank_eligible"))
    evidence_mod.qualify_row(row, config)
    return bool(row.get("project_rank_eligible"))


def _unit_representatives(
    rows: list[dict[str, Any]], config: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """One evidence-selected representative per qualified canonical unit."""
    qualified = [row for row in rows if _is_qualified_unit(row, config)]
    if not qualified:
        return []
    representatives, _groups = reference_engine.build_unit_representatives(
        qualified, config,
    )
    for rep in representatives:
        rep["agent"] = _agent_key(rep)
        rep["_agent_key"] = rep["agent"]
    return representatives


def _apply_agent_concentration(
    units: list[dict[str, Any]], config: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Apply per-agent/source share limits before the sample-size test.

    Unknown agents form one source group and never count as known independent
    agents.  Selection is deterministic and by evidence/recency/id, not by
    investment score or price.
    """
    thresholds = config.get("project_ranking", {}).get("thresholds", {})
    max_share = float(thresholds.get("max_agent_sample_share", 0.40))
    max_per_agent = int(
        config.get("project_ranking", {}).get("max_units_per_agent", 5) or 0
    )
    if max_share <= 0 or max_share >= 1:
        max_share = 1.0
    groups: dict[str, list[dict[str, Any]]] = {}
    for unit in units:
        groups.setdefault(unit.get("_agent_key") or _agent_key(unit), []).append(unit)
    for group in groups.values():
        group.sort(key=lambda row: (
            -evidence_mod.EVIDENCE_LEVEL_ORDER.get(
                evidence_mod.evidence_level(row), 0
            ),
            str(row.get("canonical_unit_id") or ""),
        ))
    selected = [unit for group in groups.values() for unit in group]
    if max_per_agent > 0:
        selected = []
        for group in groups.values():
            selected.extend(group[:max_per_agent])
    # Iteratively enforce the share control relative to the selected sample.
    while selected:
        cap = max(1, int(math.floor(max_share * len(selected))))
        by_group: dict[str, list[dict[str, Any]]] = {}
        for unit in selected:
            by_group.setdefault(unit.get("_agent_key") or _agent_key(unit), []).append(unit)
        largest = max(len(group) for group in by_group.values())
        if largest <= max(1, int(math.floor(max_share * len(selected)))):
            break
        # Trim every over-cap group deterministically.
        trimmed: list[dict[str, Any]] = []
        for key in sorted(by_group):
            trimmed.extend(by_group[key][:cap])
        if len(trimmed) == len(selected):
            break
        selected = trimmed
    known_agents = {
        key for key in (
            unit.get("_agent_key") or _agent_key(unit) for unit in selected
        ) if key != "UNKNOWN"
    }
    by_group = Counter(
        unit.get("_agent_key") or _agent_key(unit) for unit in selected
    )
    actual_max_share = (
        max(by_group.values()) / len(selected) if selected and by_group else 0.0
    )
    return selected, {
        "known_agents": len(known_agents),
        "agent_groups": len(by_group),
        "max_agent_share": round(actual_max_share, 4),
        "units_before_control": len(units),
        "units_after_control": len(selected),
        "max_agent_sample_share": max_share,
    }


def _rental_union(units: list[dict[str, Any]]) -> tuple[int, list[str]]:
    unit_ids: set[str] = set()
    fallback_lower_bound = 0
    for unit in units:
        ids = _list_value(unit.get("matched_rent_unit_ids"))
        if not ids:
            ids = _list_value(unit.get("matched_rent_listing_ids"))
        if ids:
            unit_ids.update(ids)
        else:
            count = int(_float(unit.get("independent_rent_count")) or 0)
            fallback_lower_bound = max(fallback_lower_bound, count)
    return max(len(unit_ids), fallback_lower_bound), sorted(unit_ids)


def _median_value(units: list[dict[str, Any]], *keys: str) -> tuple[float | None, float | None]:
    for key in keys:
        values = [_float(unit.get(key)) for unit in units]
        clean = [value for value in values if value is not None]
        if clean:
            return statistics.median(clean), statistics.median(clean)
    return None, None


def _first_median(units: list[dict[str, Any]], *keys: str) -> float | None:
    for key in keys:
        value = _median_raw(unit.get(key) for unit in units)
        if value is not None:
            return value
    return None


def _category_for(
    *, qualified: bool, attractive: bool, reasons: list[str],
) -> str:
    if not qualified:
        return "INSUFFICIENT_EVIDENCE"
    if not attractive:
        return "DATA_QUALIFIED_UNATTRACTIVE"
    return "QUALIFIED_WEALTH_BUILDING"


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator * 100.0, 2) if denominator else None


def _quality_rates(ads: list[dict[str, Any]]) -> dict[str, Any]:
    denominator = len(ads)
    inactive = sum(
        1 for row in ads
        if str(row.get("listing_status") or "").lower() in {"inactive", "removed", "not_found"}
        or str(row.get("verification_freshness_status") or "").upper() == "INACTIVE"
    )
    unchecked = sum(
        1 for row in ads
        if str(row.get("evidence_level") or "SEARCH_CARD_ONLY").upper() == "SEARCH_CARD_ONLY"
        and str(row.get("verification_freshness_status") or "NOT_CHECKED").upper()
        in {"NOT_CHECKED", "STALE", ""}
    )
    check_failed = sum(
        1 for row in ads
        if str(row.get("verification_freshness_status") or "").upper()
        in {"CHECK_FAILED", "STALE"}
    )
    suspicious = sum(1 for row in ads if _is_risk_high(row))
    invalid = sum(
        1 for row in ads
        if row.get("credibility_eligible") != "yes"
        or str(row.get("verification_status") or "").upper() == "REJECTED"
        or str(row.get("semantic_price_status") or "").upper() == "INVALID"
    )
    return {
        "Inactive Count": inactive,
        "Inactive Denominator": denominator,
        "Inactive Rate (%)": _rate(inactive, denominator),
        "Unchecked Count": unchecked,
        "Unchecked Denominator": denominator,
        "Unchecked Rate (%)": _rate(unchecked, denominator),
        "Verification Failure Count": check_failed,
        "Verification Failure Denominator": denominator,
        "Verification Failure Rate (%)": _rate(check_failed, denominator),
        "Suspicious Count": suspicious,
        "Suspicious Denominator": denominator,
        "Suspicious Rate (%)": _rate(suspicious, denominator),
        "Confirmed Invalid Count": invalid,
        "Confirmed Invalid Denominator": denominator,
        "Confirmed Invalid Rate (%)": _rate(invalid, denominator),
        "Suspicious Listing Rate (%)": _rate(suspicious, denominator),
    }


def _representative_near_median(
    units: list[dict[str, Any]], segment_median_price: float | None,
) -> dict[str, Any] | None:
    """Select a listing near the supported median price, not an outlier."""
    if not units:
        return None
    target = segment_median_price
    if target is None:
        target = _median_raw(unit.get("price") for unit in units)
    if target is None:
        target = 0.0

    def sort_key(unit: Mapping[str, Any]) -> tuple:
        price = _float(unit.get("price"))
        distance = abs(price - target) if price is not None else float("inf")
        return (
            distance,
            0 if str(unit.get("listing_status") or "").lower() == "active" else 1,
            -evidence_mod.EVIDENCE_LEVEL_ORDER.get(
                evidence_mod.evidence_level(unit), 0
            ),
            str(unit.get("canonical_unit_id") or ""),
        )

    return sorted(units, key=sort_key)[0]


def _build_metrics_row(
    *, label: str, project_name: str, project_id: str, units: list[dict[str, Any]],
    sample: list[dict[str, Any]], all_ads: list[dict[str, Any]], config: Mapping[str, Any],
    snapshot_date: str, segment: dict[str, Any], reasons: list[str],
    tenant_agent_info: Mapping[str, Any], rental_count: int,
) -> dict[str, Any]:
    nw_raw = _median_raw(unit.get("net_worth_monthly") for unit in sample)
    nw_values = [
        float(value) for value in (
            _float(unit.get("net_worth_monthly")) for unit in sample
        ) if value is not None
    ]
    nw_q25_raw = _quantile_raw(nw_values, 0.25)
    positive_rate = (
        round(sum(1 for value in nw_values if value > 0) / len(nw_values) * 100.0, 2)
        if nw_values else None
    )
    gross_yield = _median_raw(unit.get("gross_yield_pct") for unit in sample)
    net_yield = _median_raw(unit.get("net_yield_pct") for unit in sample)
    price = _median_raw(unit.get("price") for unit in sample)
    psf = _median_raw(unit.get("psf") for unit in sample)
    rent = _median_raw(unit.get("monthly_rent") for unit in sample)
    cash_flow = _median_raw(unit.get("net_monthly_cash_flow") for unit in sample)
    after_tax_cf = _median_raw(
        unit.get("recurring_after_tax_cash_flow") for unit in sample
    )
    stress = _median_raw(
        unit.get("stress_net_monthly_cash_flow") for unit in sample
    )
    stress_after_tax = _median_raw(
        unit.get("stress_after_tax_cash_flow") for unit in sample
    )
    coc = _median_raw(unit.get("cash_on_cash_return_pct") for unit in sample)
    initial_cash = _median_raw(
        unit.get("total_initial_cash_invested_including_renovation")
        or unit.get("cash_invested") for unit in sample
    )
    capital_efficiency_values = []
    for unit in sample:
        ratio = _float(unit.get("capital_efficiency_5y"))
        if ratio is None:
            wealth = _float(unit.get("cumulative_wealth_creation_5y"))
            invested = _float(
                unit.get("total_initial_cash_invested_including_renovation")
                or unit.get("cash_invested")
            )
            if wealth is not None and invested:
                ratio = wealth / invested
        if ratio is not None:
            capital_efficiency_values.append(ratio)
    capital_efficiency = (
        statistics.median(capital_efficiency_values)
        if capital_efficiency_values else None
    )
    stress_dscr = _median_raw(unit.get("stress_dscr") for unit in sample)
    credibility = _median_raw(unit.get("credibility_score") for unit in sample)
    representative = _representative_near_median(sample or units, price)
    active_confirmed = sum(
        1 for unit in sample
        if evidence_mod.evidence_level(unit) in evidence_mod.RANKABLE_EVIDENCE_LEVELS
    )
    rates = _quality_rates(all_ads)
    evidence_confidence = (
        "HIGH" if len(sample) >= int(
            config.get("project_ranking", {}).get("thresholds", {}).get(
                "min_credible_sale_units", 5
            )
        ) and rental_count >= int(
            config.get("project_ranking", {}).get("thresholds", {}).get(
                "min_rental_comparables", 5
            )
        ) and tenant_agent_info.get("known_agents", 0) >= int(
            config.get("project_ranking", {}).get("thresholds", {}).get(
                "min_independent_agents", 3
            )
        )
        else "MEDIUM" if sample else "LOW"
    )
    included_ids = sorted(str(unit.get("listing_id") or "") for unit in sample)
    included_set = set(included_ids)
    excluded_ids = sorted(
        str(ad.get("listing_id") or "")
        for ad in all_ads
        if str(ad.get("listing_id") or "") not in included_set
    )
    excluded_reasons: list[str] = []
    for ad in all_ads:
        if str(ad.get("listing_id") or "") in included_set:
            continue
        reason = (
            ad.get("eligibility_reasons")
            or ad.get("risk_reasons")
            or ad.get("unscored_reason")
            or "not_included_in_this_row_sample"
        )
        excluded_reasons.append(f"{ad.get('listing_id')}:{reason}")
    rental_ids: set[str] = set()
    reference_ids: set[str] = set()
    for unit in sample:
        rental_ids.update(_list_value(unit.get("matched_rent_listing_ids")))
        reference_ids.update(_list_value(unit.get("comp_listing_ids")))
    row = {
        "Project Name": project_name,
        "Location": label,
        "Build Year": _median(
            value for value in (
                _float(unit.get("build_year")) for unit in sample
            ) if value is not None
        ),
        "Tenure": _mode(unit.get("tenure") for unit in sample),
        "Typical Purchase Price": round(price, 2) if price is not None else None,
        "Median PSF": round(psf, 2) if psf is not None else None,
        "Median Monthly Rent": round(rent, 2) if rent is not None else None,
        "Median Gross Yield (%)": round(gross_yield, 2) if gross_yield is not None else None,
        "Median Net Monthly Cash Flow": round(cash_flow, 2) if cash_flow is not None else None,
        "Median Net Yield (%)": round(net_yield, 2) if net_yield is not None else None,
        "Median Cash-on-Cash ROI (%)": round(coc, 2) if coc is not None else None,
        "Median Monthly Net Worth Improvement (First 5 Years)": (
            round(nw_raw, 2) if nw_raw is not None else None
        ),
        "25th Percentile Net Worth Improvement": (
            round(nw_q25_raw, 2) if nw_q25_raw is not None else None
        ),
        "Positive Net Worth Improvement Rate (%)": positive_rate,
        "Stress Cash Flow": round(stress, 2) if stress is not None else None,
        "Unique Credible Sale Units": len(units),
        "Units Used for Medians": len(sample),
        "Unique Rental Comparables": rental_count,
        "Independent Agent Count": tenant_agent_info.get("known_agents", 0),
        "Historical Months Observed": 1,
        "Historical Consistency Score": None,
        "Suspicious Listing Rate (%)": rates["Suspicious Listing Rate (%)"],
        "Project Credibility Score": credibility,
        "Project Investment Score": None,
        "Ranking Confidence": "INSUFFICIENT_EVIDENCE",
        "Best Credible Listing URL": (representative or {}).get("url") or "",
        "Last Refreshed": snapshot_date,
        "financial_model_version": str(
            config.get("history", {}).get("financial_model_version", "3.1")
        ),
        "data_quality_version": str(
            config.get("history", {}).get("data_quality_version", "3.1")
        ),
        "Ranking Category": _category_for(
            qualified=not reasons, attractive=False, reasons=reasons,
        ),
        "Ranking Status": "UNRANKED" if reasons else "PENDING",
        "Ranking Basis": "UNQUALIFIED",
        "Qualification Reasons": "; ".join(dict.fromkeys(reasons)),
        "Best Qualified Unit Segment": segment.get("segment_label", ""),
        "Other Qualifying Segments": 0,
        "Segment Key": segment.get("segment_key", ""),
        "Segment Label": segment.get("segment_label", ""),
        "Layout Type": segment.get("layout_type", ""),
        "Property Type": segment.get("property_class", ""),
        "Size Band": segment.get("size_band", ""),
        "Typical Asking Price": round(price, 2) if price is not None else None,
        "Median Asking PSF": round(psf, 2) if psf is not None else None,
        "Estimated Monthly Rent": round(rent, 2) if rent is not None else None,
        "After-Tax Monthly Cash Flow": (
            round(after_tax_cf, 2) if after_tax_cf is not None else None
        ),
        "5Y Avg. Monthly Wealth Creation": (
            round(nw_raw, 2) if nw_raw is not None else None
        ),
        "5Y Capital Efficiency (x)": (
            round(capital_efficiency, 4) if capital_efficiency is not None else None
        ),
        "Lower-Quartile Wealth Creation": (
            round(nw_q25_raw, 2) if nw_q25_raw is not None else None
        ),
        "Positive Wealth Creation Rate": positive_rate,
        "Net Yield": round(net_yield, 2) if net_yield is not None else None,
        "Initial Cash Required": (
            round(initial_cash, 2) if initial_cash is not None else None
        ),
        "Unique Qualified Sale Units": len(units),
        "Unique Compatible Rental Units": rental_count,
        "Evidence Confidence": evidence_confidence,
        "Historical Months": 1,
        "Investment Score": None,
        "Representative Listing URL": (representative or {}).get("url") or "",
        "Evidence As Of": snapshot_date,
        "Median Stress DSCR": round(stress_dscr, 2) if stress_dscr is not None else None,
        "Active Detail Confirmed Units": active_confirmed,
        "Known Agent Count": tenant_agent_info.get("known_agents", 0),
        "Max Agent Sample Share": tenant_agent_info.get("max_agent_share"),
        "canonical_project_id": project_id,
        "_qualified_current": False,
        "_segment_key": segment.get("segment_key", ""),
        "_qualification_reasons": list(reasons),
        "_agent_info": dict(tenant_agent_info),
        "_metrics_raw": {
            "median_net_worth_5y": nw_raw,
            "lower_quartile_net_worth": nw_q25_raw,
            "median_net_monthly_cash_flow": cash_flow,
            "median_after_tax_cash_flow": after_tax_cf,
            "median_net_yield": net_yield,
            "median_gross_yield": gross_yield,
            "median_stress_dscr": stress_dscr,
            "positive_rate": positive_rate,
            "median_price": price,
        },
        "_rental_union": rental_count,
        "_rental_ids": [],
    }
    row.update(rates)
    row.update({
        "Active Detail Confirmed Units": active_confirmed,
        "Known Agent Count": tenant_agent_info.get("known_agents", 0),
        "Max Agent Sample Share": tenant_agent_info.get("max_agent_share"),
        "Included Sale Listing IDs": "; ".join(included_ids),
        "Excluded Sale Listing IDs": "; ".join(excluded_ids),
        "Excluded Sale Reasons": "; ".join(excluded_reasons),
        "Compatible Rental Listing IDs": "; ".join(sorted(rental_ids)),
        "Price Reference Evidence IDs": "; ".join(sorted(reference_ids)),
        "Tax Model": str(
            config.get("net_worth_5y", {}).get(
                "tax_model", "expected_collected_rent"
            )
        ),
        "Rent Haircut (%)": float(
            config.get("rent", {}).get("achieved_haircut_percent", 5.0)
        ),
        "Financial Model Version": str(
            config.get("history", {}).get("financial_model_version", "3.1")
        ),
        "Configuration Hash": config_validation.configuration_hash(config),
    })
    return row


def build_segment_metrics(
    all_rows: list[dict[str, Any]], config: Mapping[str, Any], snapshot_date: str,
) -> list[dict[str, Any]]:
    """Build every segment (including unqualified segments and zero-unit projects)."""
    thresholds = config.get("project_ranking", {}).get("thresholds", {})
    min_units = int(thresholds.get("min_credible_sale_units", 5))
    min_rentals = int(thresholds.get("min_rental_comparables", 5))
    min_agents = int(thresholds.get("min_independent_agents", 3))
    max_gross = float(thresholds.get("max_median_gross_yield_pct", 15.0))
    max_unit_yield = float(thresholds.get("max_unit_gross_yield_pct", 15.0))
    min_positive_rate = float(
        thresholds.get("min_positive_net_worth_rate_pct", 60.0)
    )
    require_live = bool(config.get("project_ranking", {}).get("require_live_active", True))
    require_positive_median = bool(
        config.get("project_ranking", {}).get("require_positive_median_net_worth", True)
    )
    min_conf = str(thresholds.get("min_unit_rent_confidence", "medium")).lower()

    project_groups: dict[str, list[dict[str, Any]]] = {}
    for row in all_rows:
        project_id = str(row.get("canonical_project_id") or "")
        if project_id:
            project_groups.setdefault(project_id, []).append(row)

    segment_rows: list[dict[str, Any]] = []
    for project_id in sorted(project_groups):
        ads = project_groups[project_id]
        project_name = Counter(
            str(row.get("project_name") or "") for row in ads
        ).most_common(1)[0][0] if ads else ""
        location = _location(ads)
        qualified_units = [
            row for row in ads if _is_qualified_unit(row, config)
        ]
        units = _unit_representatives(qualified_units, config)
        # Group qualified units by stable segment.
        by_segment: dict[str, list[dict[str, Any]]] = {}
        for unit in units:
            seg = segments.segment_definition(unit, config)
            by_segment.setdefault(seg["segment_key"], []).append(unit)
        if not by_segment:
            # Keep projects with zero qualified units visible in diagnostics.
            segment = segments.segment_definition(
                {"canonical_project_id": project_id, "property_type": "", "area_sqft": None},
                config,
            )
            reasons = ["no_project_rank_eligible_sale_units"]
            row = _build_metrics_row(
                label=location, project_name=project_name, project_id=project_id,
                units=[], sample=[], all_ads=ads, config=config,
                snapshot_date=snapshot_date, segment=segment, reasons=reasons,
                tenant_agent_info={"known_agents": 0, "max_agent_share": 0.0},
                rental_count=0,
            )
            row["Ranking Category"] = "INSUFFICIENT_EVIDENCE"
            row["Ranking Status"] = "UNRANKED"
            row["_qualified_current"] = False
            segment_rows.append(row)
            continue
        for seg_key in sorted(by_segment):
            seg_units = sorted(
                by_segment[seg_key], key=lambda unit: str(unit.get("canonical_unit_id") or "")
            )
            segment = segments.segment_definition(seg_units[0], config)
            reasons: list[str] = []
            if len(seg_units) < min_units:
                reasons.append(f"qualified_sale_units_below_{min_units}")
            if not require_live:
                pass
            sample, agent_info = _apply_agent_concentration(seg_units, config)
            if len(sample) < min_units:
                reasons.append(f"units_after_agent_control_below_{min_units}")
            if agent_info["known_agents"] < min_agents:
                reasons.append(f"known_independent_agents_below_{min_agents}")
            if agent_info["max_agent_share"] > float(
                thresholds.get("max_agent_sample_share", 0.40)
            ) + 1e-9:
                reasons.append("agent_sample_share_exceeded")
            rental_count, rental_ids = _rental_union(sample)
            if rental_count < min_rentals:
                reasons.append(f"compatible_rental_units_below_{min_rentals}")
            # Each unit must individually pass the medium/high rent confidence
            # and live-active gates (already included in project_rank_eligible;
            # re-check for explicit reasons/debugging).
            for unit in sample:
                confidence = str(unit.get("rent_confidence") or "none").lower()
                if _CONFIDENCE_RANK.get(confidence, 0) < _CONFIDENCE_RANK.get(min_conf, 3):
                    reasons.append("unit_rent_confidence_below_threshold")
                    break
            if require_live and any(
                str(unit.get("verification_freshness_status") or "").upper() != "ACTIVE"
                for unit in sample
            ):
                reasons.append("unit_not_live_active")
            if any(
                (_float(unit.get("gross_yield_pct")) or 0.0) > max_unit_yield
                for unit in sample
            ):
                reasons.append("unit_gross_yield_cap_exceeded")
            median_gross = _median_raw(
                unit.get("gross_yield_pct") for unit in sample
            )
            if median_gross is not None and max_gross > 0 and median_gross > max_gross:
                reasons.append("median_gross_yield_cap_exceeded")
            nw_values = [
                value for value in (
                    _float(unit.get("net_worth_monthly")) for unit in sample
                ) if value is not None
            ]
            median_nw = statistics.median(nw_values) if nw_values else None
            positive_rate = (
                sum(1 for value in nw_values if value > 0) / len(nw_values) * 100.0
                if nw_values else 0.0
            )
            if require_positive_median and (median_nw is None or median_nw <= 0):
                reasons.append("median_wealth_creation_not_positive")
            if positive_rate < min_positive_rate:
                reasons.append("positive_wealth_creation_rate_below_threshold")
            # Data qualification is separate from profitability.
            data_reasons = [
                reason for reason in reasons
                if reason in {
                    f"qualified_sale_units_below_{min_units}",
                    f"units_after_agent_control_below_{min_units}",
                    f"known_independent_agents_below_{min_agents}",
                    "agent_sample_share_exceeded",
                    f"compatible_rental_units_below_{min_rentals}",
                    "unit_rent_confidence_below_threshold",
                    "unit_not_live_active",
                    "unit_gross_yield_cap_exceeded",
                    "median_gross_yield_cap_exceeded",
                }
            ]
            data_qualified = not data_reasons
            attractive = data_qualified and not reasons
            row = _build_metrics_row(
                label=location, project_name=project_name, project_id=project_id,
                units=seg_units, sample=sample, all_ads=ads, config=config,
                snapshot_date=snapshot_date, segment=segment, reasons=reasons,
                tenant_agent_info=agent_info, rental_count=rental_count,
            )
            row["_rental_ids"] = rental_ids
            row["_data_qualified"] = data_qualified
            row["_qualified_current"] = bool(attractive)
            row["Ranking Category"] = _category_for(
                qualified=data_qualified, attractive=attractive, reasons=reasons,
            )
            row["Ranking Status"] = "UNRANKED" if reasons else "PENDING"
            if not data_qualified:
                row["Ranking Category"] = "INSUFFICIENT_EVIDENCE"
            if attractive:
                row["Ranking Confidence"] = "PROVISIONAL"
            elif data_qualified:
                row["Ranking Confidence"] = "DATA_QUALIFIED_UNATTRACTIVE"
            else:
                row["Ranking Confidence"] = "INSUFFICIENT_EVIDENCE"
            segment_rows.append(row)
    return segment_rows


def _project_summary(
    segments_rows: list[dict[str, Any]], all_rows: list[dict[str, Any]],
    config: Mapping[str, Any], snapshot_date: str,
) -> list[dict[str, Any]]:
    """Reduce segment rows to one Best Projects row per project."""
    project_groups: dict[str, list[dict[str, Any]]] = {}
    for row in segments_rows:
        project_groups.setdefault(str(row.get("canonical_project_id") or ""), []).append(row)
    all_projects = {
        str(row.get("canonical_project_id") or "") for row in all_rows
        if row.get("canonical_project_id")
    }
    for project_id in all_projects:
        project_groups.setdefault(project_id, [])
    projects: list[dict[str, Any]] = []
    for project_id in sorted(project_groups):
        group = project_groups[project_id]
        if not group:
            ads = [
                row for row in all_rows
                if str(row.get("canonical_project_id") or "") == project_id
            ]
            ads = ads or [{"canonical_project_id": project_id}]
            segment = segments.segment_definition(ads[0], config)
            row = _build_metrics_row(
                label=_location(ads), project_name=Counter(
                    str(ad.get("project_name") or "") for ad in ads
                ).most_common(1)[0][0] if ads else "",
                project_id=project_id, units=[], sample=[], all_ads=ads,
                config=config, snapshot_date=snapshot_date, segment=segment,
                reasons=["no_segment_records"], tenant_agent_info={
                    "known_agents": 0, "max_agent_share": 0.0,
                }, rental_count=0,
            )
            row["Ranking Category"] = "INSUFFICIENT_EVIDENCE"
            row["Ranking Status"] = "UNRANKED"
            projects.append(row)
            continue
        qualified = [
            row for row in group
            if row.get("Ranking Category") == "QUALIFIED_WEALTH_BUILDING"
        ]
        attractive_pool = qualified or [
            row for row in group
            if row.get("Ranking Category") == "DATA_QUALIFIED_UNATTRACTIVE"
        ]
        # Choose the strongest segment.  Ranked segments use their score (set
        # later by history application); before scoring, use median wealth and
        # lower quartile as a deterministic proxy.
        def segment_sort_key(row: Mapping[str, Any]) -> tuple:
            raw = row.get("_metrics_raw") or {}
            return (
                -(
                    _float(row.get("_project_investment_score_raw"))
                    if _float(row.get("_project_investment_score_raw")) is not None
                    else (_float(row.get("Project Investment Score")) or 0.0)
                ),
                -(_float(raw.get("median_net_worth_5y")) or -1e18),
                -(_float(raw.get("lower_quartile_net_worth")) or -1e18),
                str(row.get("Segment Key") or ""),
            )
        pool = attractive_pool or group
        best = sorted(pool, key=segment_sort_key)[0]
        project = dict(best)
        project["Best Qualified Unit Segment"] = best.get("Segment Label") or ""
        project["Other Qualifying Segments"] = max(0, len(qualified) - 1)
        # The segment table retains all segments separately; project row is
        # the strongest segment, never a mixed-bedroom average.
        projects.append(project)
    return projects


def build_current_project_metrics(
    all_rows: list[dict[str, Any]], config: Mapping[str, Any],
    rent_counts: Mapping[str, int], snapshot_date: str,
) -> list[dict[str, Any]]:
    """Compatibility entry point returning project rows from segment metrics.

    ``rent_counts`` is retained for callers that still pass project-wide
    advertisement counts.  It is explicitly a liquidity proxy and is never
    used for rental estimation quality.
    """
    if not any(row.get("canonical_project_id") for row in all_rows):
        for row in all_rows:
            if not row.get("canonical_project_id") and row.get("project_name"):
                info = __import__("identity").project_identity(row)
                row["canonical_project_id"] = info["canonical_project_id"]
    segment_rows = build_segment_metrics(all_rows, config, snapshot_date)
    projects = _project_summary(segment_rows, all_rows, config, snapshot_date)
    for project in projects:
        count = max(
            (
                int(rent_counts.get(str(ad.get("project_name") or ""), 0))
                for ad in all_rows
                if ad.get("canonical_project_id") == project.get("canonical_project_id")
            ),
            default=0,
        )
        project["Project Rental Advertisement Volume (liquidity proxy only)"] = count
    return projects


def build_project_metrics_from_segments(
    segment_rows: list[dict[str, Any]], all_rows: list[dict[str, Any]],
    config: Mapping[str, Any], snapshot_date: str,
) -> list[dict[str, Any]]:
    """Public wrapper used by the v3.1 pipeline after segment history."""
    return _project_summary(segment_rows, all_rows, config, snapshot_date)


def rank_segment_rows(segment_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank wealth-qualified segments; all other segments stay visible."""
    qualified = [
        row for row in segment_rows
        if row.get("_qualified_current")
        and row.get("Ranking Category") == "QUALIFIED_WEALTH_BUILDING"
    ]
    unqualified = [row for row in segment_rows if row not in qualified]
    qualified.sort(key=lambda row: (
        -float(
            row.get("_project_investment_score_raw")
            if row.get("_project_investment_score_raw") is not None
            else (row.get("Project Investment Score") or 0.0)
        ),
        -float((row.get("_metrics_raw") or {}).get("median_net_worth_5y") or -1e18),
        str(row.get("canonical_project_id") or ""),
        str(row.get("Segment Key") or ""),
    ))
    unqualified.sort(key=lambda row: (
        -float(
            row.get("_project_investment_score_raw")
            if row.get("_project_investment_score_raw") is not None
            else (row.get("Project Investment Score") or 0.0)
        ),
        str(row.get("canonical_project_id") or ""),
        str(row.get("Segment Key") or ""),
    ))
    for index, row in enumerate(qualified, 1):
        row["Segment Rank"] = index
        row["Rank"] = index
    for row in unqualified:
        row["Segment Rank"] = None
        row["Rank"] = None
    return qualified + unqualified


def _historical_series(
    project: Mapping[str, Any], previous: list[dict[str, Any]],
) -> dict[str, float]:
    series: dict[str, float] = {}
    segment_key = str(project.get("Segment Key") or project.get("_segment_key") or "")
    project_id = str(project.get("canonical_project_id") or "")
    current_financial_version = str(
        project.get("financial_model_version") or ""
    )
    current_quality_version = str(project.get("data_quality_version") or "")
    current_configuration_hash = str(project.get("Configuration Hash") or "")
    for row in previous:
        if row.get("canonical_project_id") != project_id:
            continue
        metrics = _history_metrics(row)
        previous_segment = str(
            row.get("segment_key") or metrics.get("Segment Key")
            or metrics.get("_segment_key") or ""
        )
        if segment_key and previous_segment and previous_segment != segment_key:
            continue
        if row.get("qualifying_history_observation") in (0, "0", False, "no", "false"):
            continue
        if str(row.get("qualification_status") or "").upper() in {"UNQUALIFIED", "INCOMPATIBLE"}:
            continue
        category = (
            metrics.get("Ranking Category") or row.get("ranking_category") or ""
        )
        if category and category != "QUALIFIED_WEALTH_BUILDING":
            continue
        previous_financial = str(
            row.get("financial_model_version") or metrics.get("financial_model_version") or ""
        )
        previous_quality = str(
            row.get("data_quality_version") or metrics.get("data_quality_version") or ""
        )
        if current_financial_version and previous_financial and previous_financial != current_financial_version:
            continue
        if current_quality_version and previous_quality and previous_quality != current_quality_version:
            continue
        previous_configuration_hash = str(
            row.get("configuration_hash")
            or metrics.get("Configuration Hash") or ""
        )
        if (
            current_configuration_hash
            and previous_configuration_hash
            and previous_configuration_hash != current_configuration_hash
        ):
            # Changed configuration/model must not silently combine
            # incompatible historical performance.
            continue
        value = _float(metrics.get("median_net_worth_5y"))
        if value is None:
            continue
        month = str(row.get("snapshot_month") or metrics.get("snapshot_month") or "")
        if month:
            series[month] = value
    return series


def _history_metrics(row: Mapping[str, Any]) -> dict[str, Any]:
    metrics = row.get("metrics") if isinstance(row, Mapping) else None
    if isinstance(metrics, Mapping):
        return dict(metrics)
    raw = row.get("metrics_json")
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return dict(row)


def historical_consistency(series: list[float], config: Mapping[str, Any]) -> dict[str, Any]:
    cfg = config.get("project_ranking", {}).get("thresholds", {})
    min_months = int(cfg.get("min_snapshots", 3))
    if len(series) < min_months:
        return {
            "score": None, "positive_rate": None, "stability": None,
            "months": len(series),
        }
    positives = sum(1 for value in series if value > 0) / len(series)
    mean = statistics.fmean(series)
    stdev = statistics.pstdev(series) if len(series) > 1 else 0.0
    if mean > 0:
        stability = 1.0 / (1.0 + stdev / mean)
    else:
        stability = 0.0
    positive_weight = float(cfg.get("positive_month_weight", 0.60))
    stability_weight = float(cfg.get("performance_stability_weight", 0.40))
    score = 100.0 * (positive_weight * positives + stability_weight * stability)
    return {
        "score": round(score, 2),
        "positive_rate": round(positives * 100, 2),
        "stability": round(stability, 4),
        "months": len(series),
    }


def _evidence_reliability_score(
    project: Mapping[str, Any], config: Mapping[str, Any],
) -> float:
    thresholds = config.get("project_ranking", {}).get("thresholds", {})
    min_units = float(thresholds.get("min_credible_sale_units", 5))
    min_rentals = float(thresholds.get("min_rental_comparables", 5))
    min_agents = float(thresholds.get("min_independent_agents", 3))
    units = float(project.get("Units Used for Medians") or 0)
    rentals = float(project.get("Unique Compatible Rental Units") or 0)
    agents = float(project.get("Known Agent Count") or 0)
    active = float(project.get("Active Detail Confirmed Units") or 0)
    sample = max(units, 1.0)
    parts = [
        score_mod.bounded_score(units, min_units),
        score_mod.bounded_score(rentals, min_rentals),
        score_mod.bounded_score(agents, min_agents),
        10.0 * (active / sample),
    ]
    # The last part is a share, not an unbounded count; keep it in 0-10.
    return sum(parts) / len(parts)


def _project_components(
    project: Mapping[str, Any], config: Mapping[str, Any],
) -> dict[str, float | None]:
    ranking_cfg = config.get("ranking", {}).get("thresholds", {})
    raw = project.get("_metrics_raw") or {}
    nw = raw.get("median_net_worth_5y")
    q25 = raw.get("lower_quartile_net_worth")
    cash_flow = raw.get("median_net_monthly_cash_flow")
    net_yield = raw.get("median_net_yield")
    nw_scale = float(ranking_cfg.get("net_worth_perfect_monthly", 500))
    cf_scale = float(ranking_cfg.get("net_monthly_cash_flow_perfect", 500))
    yield_scale = float(ranking_cfg.get("net_rental_yield_perfect", 3.0))
    components: dict[str, float | None] = {
        "median_net_worth_5y": score_mod.bounded_score(nw or 0.0, nw_scale),
        "median_after_tax_cash_flow": score_mod.bounded_score(
            (raw.get("median_after_tax_cash_flow") or 0.0), cf_scale
        ),
        "lower_quartile_net_worth": score_mod.bounded_score(q25 or 0.0, nw_scale),
        "historical_consistency": (
            float(project.get("Historical Consistency Score")) / 10.0
            if project.get("Historical Consistency Score") is not None else None
        ),
        "median_net_yield": score_mod.bounded_score(net_yield or 0.0, yield_scale),
        "stress_resilience": score_mod.score_stress_resilience(
            raw.get("median_stress_dscr"),
            float(ranking_cfg.get("stress_dscr_perfect", 1.25)),
            float(ranking_cfg.get("stress_dscr_zero", 0.75)),
        ),
        "evidence_reliability": _evidence_reliability_score(project, config),
    }
    return components


def _project_investment_score(
    project: Mapping[str, Any], config: Mapping[str, Any],
) -> tuple[float, dict[str, float | None]]:
    weights = config.get("project_ranking", {}).get("weights", {})
    components = _project_components(project, config)
    active = {
        key: float(weights.get(key, 0.0))
        for key, value in components.items()
        if value is not None
    }
    total_weight = sum(active.values())
    if total_weight <= 0:
        return 0.0, components
    raw = sum((components[key] or 0.0) * weight for key, weight in active.items())
    return 10.0 * raw / total_weight, components


def apply_history_to_projects(
    projects: list[dict[str, Any]], previous_project_rows: list[dict[str, Any]],
    config: Mapping[str, Any], current_month: str,
) -> list[dict[str, Any]]:
    pr_cfg = config.get("project_ranking", {})
    strong_months = int(pr_cfg.get("thresholds", {}).get("strong_snapshots", 6))
    min_months = int(pr_cfg.get("thresholds", {}).get("min_snapshots", 3))
    for project in projects:
        series = _historical_series(project, previous_project_rows)
        current_value = (project.get("_metrics_raw") or {}).get("median_net_worth_5y")
        if current_value is not None:
            series[str(current_month)] = float(current_value)
        # Only actual observed months count; missing months are never zeros.
        months = len(series)
        values = list(series.values())
        consistency = historical_consistency(values, config)
        project["Historical Months Observed"] = months
        project["Historical Months"] = months
        project["Historical Consistency Score"] = consistency["score"]
        project["_historical_consistency"] = consistency
        category = project.get("Ranking Category")
        if category != "QUALIFIED_WEALTH_BUILDING":
            if category == "INSUFFICIENT_EVIDENCE":
                project["_project_investment_score_raw"] = None
                project["Project Investment Score"] = None
                project["Investment Score"] = None
                project["_components"] = {}
            else:
                score, components = _project_investment_score(project, config)
                project["_project_investment_score_raw"] = score
                project["Project Investment Score"] = round(score, 4)
                project["Investment Score"] = round(score, 4)
                project["_components"] = components
            project["Ranking Confidence"] = (
                "INSUFFICIENT_EVIDENCE"
                if category == "INSUFFICIENT_EVIDENCE"
                else "DATA_QUALIFIED_UNATTRACTIVE"
            )
            project["Ranking Status"] = (
                "UNRANKED" if category == "INSUFFICIENT_EVIDENCE"
                else "UNRANKED_UNATTRACTIVE"
            )
            project["Ranking Basis"] = "UNQUALIFIED"
            continue
        score, components = _project_investment_score(project, config)
        project["_project_investment_score_raw"] = score
        project["Project Investment Score"] = round(score, 4)
        project["Investment Score"] = round(score, 4)
        project["_components"] = components
        if months >= strong_months:
            project["Ranking Confidence"] = "HISTORICAL_STRONG"
        elif months >= min_months:
            project["Ranking Confidence"] = "HISTORICAL_MEDIUM"
        else:
            project["Ranking Confidence"] = "PROVISIONAL"
        project["Ranking Basis"] = (
            "HISTORICAL_QUALIFYING_MONTHS"
            if months >= min_months else "CURRENT_SNAPSHOT_ONLY"
        )
        # Historical truthfulness: unknown history is not confirmed history.
        project["Ranking Status"] = "RANKED"
        project["Qualification Reasons"] = ""
    return projects


def rank_project_rows(projects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank wealth-qualified projects; all others remain visible and unranked."""
    qualified = [
        project for project in projects
        if project.get("_qualified_current")
        and project.get("Ranking Category") == "QUALIFIED_WEALTH_BUILDING"
    ]
    unqualified = [project for project in projects if project not in qualified]
    qualified.sort(key=lambda project: (
        -float(
            project.get("_project_investment_score_raw")
            if project.get("_project_investment_score_raw") is not None
            else (project.get("Project Investment Score") or 0.0)
        ),
        -float(
            (project.get("_metrics_raw") or {}).get("median_net_worth_5y") or -1e18
        ),
        str(project.get("Project Name") or ""),
        str(project.get("Segment Key") or ""),
    ))
    unqualified.sort(key=lambda project: (
        -float(
            project.get("_project_investment_score_raw")
            if project.get("_project_investment_score_raw") is not None
            else (project.get("Project Investment Score") or 0.0)
        ),
        str(project.get("Project Name") or ""),
        str(project.get("Segment Key") or ""),
    ))
    for index, project in enumerate(qualified, 1):
        project["Rank"] = index
        project["Ranking Status"] = "RANKED"
    for project in unqualified:
        project["Rank"] = None
        if project.get("Ranking Category") == "INSUFFICIENT_EVIDENCE":
            project["Ranking Status"] = "UNRANKED"
        elif project.get("Ranking Category") == "DATA_QUALIFIED_UNATTRACTIVE":
            project["Ranking Status"] = "UNRANKED_UNATTRACTIVE"
    return qualified + unqualified


def flatten_project_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        try:
            metrics = json.loads(row.get("metrics_json") or "{}")
        except Exception:
            metrics = {}
        rank = metrics.get("Rank")
        flattened = {
            "Snapshot Month": row.get("snapshot_month"),
            "Rank": rank if isinstance(rank, (int, float)) else "—",
        }
        for key in PROJECT_COLUMNS:
            if key == "Rank":
                continue
            flattened[key] = metrics.get(key, "")
        out.append(flattened)
    out.sort(key=lambda r: (
        str(r.get("Snapshot Month") or ""),
        0 if isinstance(r.get("Rank"), (int, float)) else 1,
        r.get("Rank") if isinstance(r.get("Rank"), (int, float)) else 999999,
        str(r.get("Project Name") or ""),
    ))
    return out


def _location(rows: list[dict[str, Any]]) -> str:
    areas = [str(r.get("area_name") or "").strip() for r in rows if r.get("area_name")]
    states = [
        str(r.get("state") or "").strip().replace("_", " ")
        for r in rows if r.get("state")
    ]
    area = Counter(areas).most_common(1)[0][0] if areas else ""
    state = Counter(states).most_common(1)[0][0] if states else ""
    if area and state:
        return f"{area}, {state}"
    return area or state


__all__ = [
    "PROJECT_COLUMNS",
    "BEST_PROJECT_VISIBLE_COLUMNS",
    "SEGMENT_COLUMNS",
    "build_segment_metrics",
    "build_current_project_metrics",
    "build_project_metrics_from_segments",
    "rank_segment_rows",
    "apply_history_to_projects",
    "rank_project_rows",
    "historical_consistency",
    "flatten_project_rows",
]
