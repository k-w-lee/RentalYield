#!/usr/bin/env python3
"""Best-project aggregation for v3.

Unit-level metrics are computed first, then project medians for one snapshot,
then historical consistency across independent monthly snapshots. The output
is deliberately based on medians/percentiles rather than sums or means so one
cheap unit, one duplicate ad or one agent's volume cannot dominate a project's
ranking.
"""

from __future__ import annotations

import json
import math
import statistics
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

import score as score_mod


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
]


def _float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _median(values: Iterable[Any]) -> float | None:
    clean = [float(v) for v in values if v not in (None, "")]
    return round(statistics.median(clean), 2) if clean else None


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    pos = (len(ordered) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return round(ordered[lo], 2)
    weight = pos - lo
    return round(ordered[lo] * (1 - weight) + ordered[hi] * weight, 2)


def _mode(values: Iterable[Any]) -> Any:
    clean = [v for v in values if v not in (None, "")]
    if not clean:
        return ""
    return Counter(clean).most_common(1)[0][0]


def _is_risk_high(row: Mapping[str, Any]) -> bool:
    # "requires_manual" is also set for ordinary missing comparables; it is an
    # uncertainty flag, not evidence of a suspicious listing.
    return (
        row.get("credibility_eligible") != "yes"
        or str(row.get("risk_level") or "").upper() in {"HIGH", "CRITICAL"}
    )


def _sample_units_by_agent(
    units: list[dict[str, Any]], max_per_agent: int,
) -> list[dict[str, Any]]:
    """Stable per-agent cap on units used for project medians.

    The cap prevents one agent's many listings from swamping the median
    sample. The *total* unique-unit count is reported separately.
    """
    if max_per_agent <= 0:
        return units
    groups: dict[str, list[dict[str, Any]]] = {}
    for unit in units:
        agent = str(unit.get("agent") or "Unknown").strip() or "Unknown"
        groups.setdefault(agent, []).append(unit)
    selected: list[dict[str, Any]] = []
    for group in groups.values():
        group.sort(key=lambda x: str(x.get("canonical_unit_id") or ""))
        selected.extend(group[:max_per_agent])
    return selected


_CONFIDENCE_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3}


def _unit_representatives(
    rows: list[dict[str, Any]], min_rent_confidence: str = "medium",
) -> list[dict[str, Any]]:
    """One representative per canonical unit among credible, scored listings."""
    groups: dict[str, list[dict[str, Any]]] = {}
    minimum_confidence = _CONFIDENCE_RANK.get(str(min_rent_confidence or "medium").lower(), 2)
    for row in rows:
        if row.get("credibility_eligible") != "yes":
            continue
        if _float(row.get("monthly_rent")) is None:
            continue
        if _float(row.get("net_worth_monthly")) is None:
            continue
        if _CONFIDENCE_RANK.get(str(row.get("rent_confidence") or "none").lower(), 0) < minimum_confidence:
            continue
        unit_id = row.get("canonical_unit_id")
        if not unit_id:
            continue
        groups.setdefault(unit_id, []).append(row)
    reps = []
    for unit_id, group in groups.items():
        group.sort(key=lambda r: (
            -float(r.get("adjusted_score") or 0),
            -float(r.get("credibility_score") or 0),
            -int(r.get("listing_id") or 0),
        ))
        rep = dict(group[0])
        rep["agent"] = rep.get("listing_agent") or "Unknown"
        rep["duplicate_group_size"] = len(group)
        reps.append(rep)
    return reps


def _project_median_score(
    rows: list[dict[str, Any]], key: str,
) -> float | None:
    return _median(row.get(key) for row in rows)


def _historical_series(
    project_id: str, previous: list[dict[str, Any]],
) -> dict[str, float]:
    series: dict[str, float] = {}
    for row in previous:
        if row.get("canonical_project_id") != project_id:
            continue
        value = _float(row.get("median_net_worth_5y"))
        if value is not None:
            series[str(row.get("snapshot_month"))] = value
    return series


def historical_consistency(series: list[float], config: Mapping[str, Any]) -> dict[str, Any]:
    """Positive-month rate + variability of monthly median net worth.

    Returns a 0-100 score only when at least the configured number of
    independent months exists. One/few months remain provisional.
    """
    cfg = config.get("project_ranking", {}).get("thresholds", {})
    min_months = int(cfg.get("min_snapshots", 3))
    if len(series) < min_months:
        return {"score": None, "positive_rate": None, "stability": None, "months": len(series)}
    positives = sum(1 for value in series if value > 0) / len(series)
    mean = statistics.fmean(series)
    if len(series) > 1:
        stdev = statistics.pstdev(series)
    else:
        stdev = 0.0
    if mean > 0:
        cv = stdev / mean
        stability = 1.0 / (1.0 + cv)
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


def _project_components(project: dict[str, Any], config: Mapping[str, Any]) -> dict[str, float]:
    ranking_cfg = config.get("ranking", {}).get("thresholds", {})
    components = {
        "median_net_worth_5y": score_mod.score_net_worth(
            project.get("Median Monthly Net Worth Improvement (First 5 Years)"),
            float(ranking_cfg.get("net_worth_perfect_monthly", 500)),
        ),
        "median_net_monthly_cash_flow": score_mod.score_cash_flow(
            project.get("Median Net Monthly Cash Flow") or 0.0,
            float(ranking_cfg.get("net_monthly_cash_flow_perfect", 500)),
        ),
        "listing_credibility": max(
            0.0, min(10.0, float(project.get("Project Credibility Score") or 0.0) / 10.0),
        ),
        "median_net_rental_yield": score_mod.score_net_yield(
            project.get("Median Net Yield (%)") or 0.0,
            float(ranking_cfg.get("net_rental_yield_perfect", 3.0)),
        ),
        "rental_market_evidence": float(project.get("_rental_evidence_score") or 0.0),
        "stress_resilience": float(project.get("_stress_resilience_score") or 0.0),
    }
    history_score = project.get("Historical Consistency Score")
    components["historical_consistency"] = (
        float(history_score) / 10.0 if history_score is not None else None
    )
    return components


def _project_investment_score(
    project: dict[str, Any], config: Mapping[str, Any],
) -> tuple[float, dict[str, float]]:
    weights = config.get("project_ranking", {}).get("weights", {})
    components = _project_components(project, config)
    # Weights whose components are unavailable (typically historical
    # consistency before three months) are removed and remaining weights are
    # renormalised. This yields a provisional current-snapshot score rather
    # than unfairly treating unknown history as zero.
    active = {
        key: float(weights.get(key, 0.0))
        for key, value in components.items()
        if value is not None
    }
    total_weight = sum(active.values())
    if total_weight <= 0:
        return 0.0, components
    raw = sum((components[key] or 0.0) * weight for key, weight in active.items())
    return round(10.0 * raw / total_weight, 4), components


def build_current_project_metrics(
    all_rows: list[dict[str, Any]], config: Mapping[str, Any],
    rent_counts: Mapping[str, int], snapshot_date: str,
) -> list[dict[str, Any]]:
    """Unit-level aggregation for the current snapshot.

    ``all_rows`` should include scored and unscored current property ads. The
    financial medians use credible, scored, unique units only. Suspicious-rate
    counts use all advertising rows in the project.
    """
    pr_cfg = config.get("project_ranking", {})
    thresholds = pr_cfg.get("thresholds", {})
    min_units = int(thresholds.get("min_credible_sale_units", 5))
    min_rent = int(thresholds.get("min_rental_comparables", 5))
    max_per_agent = int(pr_cfg.get("max_units_per_agent", 5) or 0)
    max_gross_yield = thresholds.get("max_median_gross_yield_pct", 15.0)
    require_positive_median_nw = bool(
        pr_cfg.get("require_positive_median_net_worth", False)
    )
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in all_rows:
        project_id = row.get("canonical_project_id")
        if not project_id:
            continue
        groups.setdefault(project_id, []).append(row)

    projects: list[dict[str, Any]] = []
    for project_id, ads in groups.items():
        units = _unit_representatives(
            ads, str(thresholds.get("min_unit_rent_confidence", "medium")),
        )
        if not units:
            continue
        sample = _sample_units_by_agent(units, max_per_agent)
        nw_values = [float(u["net_worth_monthly"]) for u in sample if _float(u.get("net_worth_monthly")) is not None]
        nw_q25 = _quantile(nw_values, 0.25)
        median_gross_yield = _median(u.get("gross_yield_pct") for u in sample)
        median_nw = _median(nw_values)
        nw_positive = (
            round(sum(1 for value in nw_values if value > 0) / len(nw_values) * 100.0, 2)
            if nw_values else None
        )
        project_names = Counter(str(a.get("project_name") or "") for a in ads)
        project_name = (project_names.most_common(1)[0][0] if project_names else "")
        rental_count = max(
            (int(rent_counts.get(str(a.get("project_name") or ""), 0)) for a in ads),
            default=0,
        )
        qualified_current = bool(
            len(units) >= min_units and rental_count >= min_rent
            and (
                not require_positive_median_nw
                or (median_nw is not None and median_nw > 0)
            )
            and (
                max_gross_yield in (None, 0, 0.0)
                or (median_gross_yield is not None
                    and float(median_gross_yield) <= float(max_gross_yield))
            )
        )
        agents = {str(u.get("agent") or "Unknown") for u in units}
        suspicious = sum(1 for a in ads if _is_risk_high(a))
        suspicious_rate = round(suspicious / len(ads) * 100.0, 2) if ads else None
        rep_cred = _median(float(u.get("credibility_score") or 0.0) for u in units)
        rental_evidence = _median(float(u.get("rental_evidence_score") or 0.0) for u in sample)
        stress_resilience = _median(float(u.get("stress_resilience_score") or 0.0) for u in sample)
        best = sorted(
            units,
            key=lambda u: (
                1 if u.get("listing_status") == "active" else 0,
                float(u.get("adjusted_score") or 0),
                float(u.get("credibility_score") or 0),
            ),
            reverse=True,
        )[0]
        project = {
            "canonical_project_id": project_id,
            "project_name": project_name,
            "Project Name": project_name,
            "Location": _location(ads),
            "Build Year": _median(float(u["build_year"]) for u in sample if _float(u.get("build_year")) is not None),
            "Tenure": _mode(u.get("tenure") for u in sample),
            "Typical Purchase Price": _median(u.get("price") for u in sample),
            "Median PSF": _median(u.get("psf") for u in sample),
            "Median Monthly Rent": _median(u.get("monthly_rent") for u in sample),
            "Median Gross Yield (%)": median_gross_yield,
            "Median Net Monthly Cash Flow": _median(u.get("net_monthly_cash_flow") for u in sample),
            "Median Net Yield (%)": _median(u.get("net_yield_pct") for u in sample),
            "Median Cash-on-Cash ROI (%)": _median(u.get("cash_on_cash_return_pct") for u in sample),
            "Median Monthly Net Worth Improvement (First 5 Years)": median_nw,
            "25th Percentile Net Worth Improvement": nw_q25,
            "Positive Net Worth Improvement Rate (%)": nw_positive,
            "Stress Cash Flow": _median(u.get("stress_net_monthly_cash_flow") for u in sample),
            "Unique Credible Sale Units": len(units),
            "Units Used for Medians": len(sample),
            "Unique Rental Comparables": rental_count,
            "Independent Agent Count": len(agents),
            "Historical Months Observed": 1,
            "Historical Consistency Score": None,
            "Suspicious Listing Rate (%)": suspicious_rate,
            "Project Credibility Score": rep_cred,
            "Project Investment Score": None,
            "Ranking Confidence": "PROVISIONAL" if qualified_current else "INSUFFICIENT_EVIDENCE",
            "Best Credible Listing URL": best.get("url") or "",
            "Last Refreshed": snapshot_date,
            "_rental_evidence_score": rental_evidence or 0.0,
            "_stress_resilience_score": stress_resilience or 0.0,
            "_qualified_current": qualified_current,
            "_unit_ids": sorted(str(u.get("canonical_unit_id") or "") for u in units),
        }
        projects.append(project)
    return projects


def _location(rows: list[dict[str, Any]]) -> str:
    areas = [str(r.get("area_name") or "").strip() for r in rows if r.get("area_name")]
    states = [str(r.get("state") or "").strip().replace("_", " ") for r in rows if r.get("state")]
    area = Counter(areas).most_common(1)[0][0] if areas else ""
    state = Counter(states).most_common(1)[0][0] if states else ""
    if area and state:
        return f"{area}, {state}"
    return area or state


def apply_history_to_projects(
    projects: list[dict[str, Any]], previous_project_rows: list[dict[str, Any]],
    config: Mapping[str, Any], current_month: str,
) -> list[dict[str, Any]]:
    """Add prior monthly series, consistency score and final project scores."""
    pr_cfg = config.get("project_ranking", {})
    strong_months = int(pr_cfg.get("thresholds", {}).get("strong_snapshots", 6))
    min_months = int(pr_cfg.get("thresholds", {}).get("min_snapshots", 3))
    for project in projects:
        series = _historical_series(project["canonical_project_id"], previous_project_rows)
        # Current observation overrides any earlier run in the same month.
        current_value = project.get("Median Monthly Net Worth Improvement (First 5 Years)")
        if current_value is not None:
            series[current_month] = float(current_value)
        months = len(series)
        values = list(series.values())
        consistency = historical_consistency(values, config)
        project["Historical Months Observed"] = months
        project["Historical Consistency Score"] = consistency["score"]
        project["_historical_consistency"] = consistency
        score, components = _project_investment_score(project, config)
        project["Project Investment Score"] = score
        project["_components"] = components
        if not project.get("_qualified_current"):
            project["Ranking Confidence"] = "INSUFFICIENT_EVIDENCE"
        elif months >= strong_months:
            project["Ranking Confidence"] = "HISTORICAL_STRONG"
        elif months >= min_months:
            project["Ranking Confidence"] = "HISTORICAL_MEDIUM"
        else:
            project["Ranking Confidence"] = "PROVISIONAL"
        if project["Historical Consistency Score"] is None:
            # Current snapshot only; no historical evidence has been invented.
            project["Historical Months Observed"] = max(1, months)
    return projects


def rank_project_rows(projects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank current-evidence-qualified projects; unranked projects stay visible."""
    qualified = [p for p in projects if p.get("_qualified_current")]
    unqualified = [p for p in projects if not p.get("_qualified_current")]
    qualified.sort(key=lambda p: (
        -float(p.get("Project Investment Score") or 0),
        str(p.get("project_name") or ""),
    ))
    unqualified.sort(key=lambda p: (
        -float(p.get("Project Investment Score") or 0),
        str(p.get("project_name") or ""),
    ))
    for index, project in enumerate(qualified, 1):
        project["Rank"] = index
    for project in unqualified:
        project["Rank"] = None
    return qualified + unqualified


def flatten_project_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten SQLite project_history rows into the user-facing sheet shape."""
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


__all__ = [
    "PROJECT_COLUMNS",
    "build_current_project_metrics",
    "apply_history_to_projects",
    "rank_project_rows",
    "historical_consistency",
    "flatten_project_rows",
]
