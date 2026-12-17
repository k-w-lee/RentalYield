#!/usr/bin/env python3
"""Scoring engine for the PropertyGuru rental yield shortlist.

Seven components, each normalised to 0-10, then combined with configurable
weights. The model is a shortlisting aid, not a valuation or investment
recommendation.
"""

from __future__ import annotations

from typing import Mapping

WEIGHT_KEYS = (
    "net_cash_flow",
    "net_rental_yield",
    "rental_demand",
    "price_vs_similar",
    "mrt_access",
    "competition_risk",
    "building_quality",
)

INVESTMENT_WEIGHT_KEYS = (
    "net_worth_5y",
    "net_monthly_cash_flow",
    "net_rental_yield",
    "cash_on_cash",
    "rental_evidence",
    "stress_resilience",
    "connectivity_age",
)

PROJECT_WEIGHT_KEYS = (
    "median_net_worth_5y",
    "median_after_tax_cash_flow",
    "lower_quartile_net_worth",
    "historical_consistency",
    "median_net_yield",
    "stress_resilience",
    "evidence_reliability",
)


def validate_weights(weights: Mapping[str, float]) -> None:
    """Ensure all seven weights exist, are non-negative and sum to 1."""
    missing = [key for key in WEIGHT_KEYS if key not in weights]
    if missing:
        raise ValueError(f"Missing scoring weights: {', '.join(missing)}")
    extra = sorted(set(weights) - set(WEIGHT_KEYS))
    if extra:
        raise ValueError(f"Unknown scoring weights: {', '.join(extra)}")
    for key in WEIGHT_KEYS:
        if float(weights[key]) < 0:
            raise ValueError(f"Scoring weight {key!r} cannot be negative")
    total = sum(float(weights[key]) for key in WEIGHT_KEYS)
    if abs(total - 1.0) > 1e-6:
        raise ValueError(f"Scoring weights must sum to 1.0, got {total:.6f}")


def validate_investment_weights(weights: Mapping[str, float]) -> None:
    """Validate the v3 credibility-adjusted investment weights."""
    missing = [key for key in INVESTMENT_WEIGHT_KEYS if key not in weights]
    if missing:
        raise ValueError(f"Missing investment weights: {', '.join(missing)}")
    extra = sorted(set(weights) - set(INVESTMENT_WEIGHT_KEYS))
    if extra:
        raise ValueError(f"Unknown investment weights: {', '.join(extra)}")
    for key in INVESTMENT_WEIGHT_KEYS:
        if float(weights[key]) < 0:
            raise ValueError(f"Investment weight {key!r} cannot be negative")
    total = sum(float(weights[key]) for key in INVESTMENT_WEIGHT_KEYS)
    if abs(total - 1.0) > 1e-6:
        raise ValueError(f"Investment weights must sum to 1.0, got {total:.6f}")


def validate_project_weights(weights: Mapping[str, float]) -> None:
    """Validate the project-segment investment weights (v3.1)."""
    missing = [key for key in PROJECT_WEIGHT_KEYS if key not in weights]
    if missing:
        raise ValueError(f"Missing project weights: {', '.join(missing)}")
    extra = sorted(set(weights) - set(PROJECT_WEIGHT_KEYS))
    if extra:
        raise ValueError(f"Unknown project weights: {', '.join(extra)}")
    for key in PROJECT_WEIGHT_KEYS:
        if float(weights[key]) < 0:
            raise ValueError(f"Project weight {key!r} cannot be negative")
    total = sum(float(weights[key]) for key in PROJECT_WEIGHT_KEYS)
    if abs(total - 1.0) > 1e-6:
        raise ValueError(f"Project weights must sum to 1.0, got {total:.6f}")


def bounded_score(value: float, scale: float, *, maximum: float = 10.0) -> float:
    """Strictly increasing, bounded normalisation for project components.

    Unlike a hard threshold, this never assigns identical maximum scores to
    materially different outcomes.  Non-positive values score zero.
    """
    if scale <= 0:
        raise ValueError("scale must be positive")
    if value <= 0:
        return 0.0
    return maximum * (value / (value + scale))


def _linear_score(value: float, perfect: float, zero: float) -> float:
    """Linear interpolation where value == perfect scores 10, zero scores 0."""
    if perfect == zero:
        return 5.0
    clamped = max(min(value, perfect), zero)
    return 10.0 * (clamped - zero) / (perfect - zero)


def score_cash_flow(net_monthly_cf: float, perfect: float = 500.0) -> float:
    """Net cash flow >= perfect -> 10, <= 0 -> 0."""
    return _linear_score(net_monthly_cf, perfect, 0.0)


def score_net_yield(net_yield_pct: float, perfect: float = 3.0) -> float:
    """Net yield >= perfect -> 10, <= 0 -> 0.

    The default 3% reflects the upper end of the current Klang Valley
    high-rise net-yield range (roughly 1.5%-3%) rather than the old 6% target.
    """
    return _linear_score(net_yield_pct, perfect, 0.0)


def score_net_worth(monthly_net_worth: float | None, perfect: float = 500.0) -> float:
    """Five-year average monthly net-worth improvement: 0 -> 0, perfect -> 10."""
    if monthly_net_worth is None:
        return 0.0
    return _linear_score(monthly_net_worth, perfect, 0.0)


def score_cash_on_cash(cash_on_cash_pct: float | None, perfect: float = 10.0) -> float:
    if cash_on_cash_pct is None:
        return 0.0
    return _linear_score(cash_on_cash_pct, perfect, 0.0)


def score_stress_resilience(
    stress_dscr: float | None,
    perfect: float = 1.25,
    zero: float = 0.75,
) -> float:
    """Reducing-rate stress debt-service resilience.

    A cash buyer has no debt-service risk and receives full credit. A DSCR at
    or above ``perfect`` gets 10; at or below ``zero`` gets 0.
    """
    if stress_dscr is None:
        return 10.0
    return _linear_score(stress_dscr, perfect, zero)


def score_rental_evidence(
    rent_listing_count: int,
    confidence: str | None,
    *,
    full_credit_count: int = 20,
    confidence_scores: Mapping[str, float] | None = None,
    depth_weight: float = 0.60,
    confidence_weight: float = 0.40,
) -> float:
    """Combine rental depth with rent-comparable confidence.

    This differs from the v2 demand proxy by explicitly penalising low
    confidence/psf-fallback rental evidence, not just counting listings.
    """
    if full_credit_count <= 0:
        raise ValueError("full_credit_count must be positive")
    depth = min(10.0, 10.0 * max(int(rent_listing_count), 0) / full_credit_count)
    scores = {
        "high": 10.0, "medium": 7.0, "low": 3.0, "none": 0.0,
    }
    if confidence_scores:
        scores.update({str(k).lower(): float(v) for k, v in confidence_scores.items()})
    conf = scores.get(str(confidence or "none").lower(), 0.0)
    total_weight = depth_weight + confidence_weight
    if total_weight <= 0:
        return 0.0
    return (depth * depth_weight + conf * confidence_weight) / total_weight


def score_connectivity_age(
    mrt_score: float,
    age_score: float,
    *,
    mrt_weight: float = 0.60,
    age_weight: float = 0.40,
) -> float:
    total = mrt_weight + age_weight
    if total <= 0:
        return 0.0
    return (max(0.0, min(10.0, mrt_score)) * mrt_weight
            + max(0.0, min(10.0, age_score)) * age_weight) / total


def score_rental_demand(
    rent_listing_count: int,
    full_credit_count: int = 20,
) -> float:
    """Rental market depth proxy: 0 listings -> 0, 20+ -> 10.

    A larger active rental pool is a *liquidity/demand proxy* only. It can
    also indicate oversupply, so it should not be read as occupancy. Scores
    linearly from 0 to ``full_credit_count``; counts above the threshold cap
    at 10. The scraper's default one-page project search retrieves at most 20
    clean rent listings, so 20 is the practical saturation point.
    """
    if rent_listing_count <= 0:
        return 0.0
    if full_credit_count <= 0:
        raise ValueError("full_credit_count must be positive")
    return min(10.0, 10.0 * rent_listing_count / full_credit_count)


def score_price_vs_similar(
    listing_psf: float,
    comparable_median_psf: float,
) -> float:
    """Sale psf vs comparable median.

    20% below median -> 10, equal -> 5, 20% above -> 0. No comparison -> 5.
    """
    if comparable_median_psf <= 0 or listing_psf <= 0:
        return 5.0

    ratio = listing_psf / comparable_median_psf
    raw = 10.0 - ((ratio - 0.8) / 0.4) * 10.0
    return max(0.0, min(10.0, raw))


def score_mrt_access(manual_score: float) -> float:
    """MRT/LRT/job-hub access, passed in as a 0-10 area-level proxy."""
    return max(0.0, min(10.0, manual_score))


def score_competition(sale_listing_count: int) -> float:
    """Similar active sale listings in the same project.

    <= 5 -> 10 (low resale competition), >= 30 -> 0 (high competition).
    """
    return _linear_score(-sale_listing_count, -5, -30)


def score_building_quality(
    build_year: int | None,
    min_year: int = 2008,
    max_year: int = 2026,
) -> float:
    """Age proxy: newest -> 10, oldest -> 0.

    Missing build year returns a neutral 5 rather than silently treating the
    property as the oldest possible building (the previous behaviour).
    """
    if build_year is None or build_year <= 0:
        return 5.0
    return _linear_score(build_year, max_year, min_year)


def compute_weighted_score(
    cash_flow_score: float,
    net_yield_score: float,
    rental_demand_score: float,
    price_vs_similar_score: float,
    mrt_score: float,
    competition_score: float,
    quality_score: float,
    weights: Mapping[str, float],
) -> float:
    """Compute the weighted score after validating the weights."""
    validate_weights(weights)
    total = (
        cash_flow_score * float(weights["net_cash_flow"])
        + net_yield_score * float(weights["net_rental_yield"])
        + rental_demand_score * float(weights["rental_demand"])
        + price_vs_similar_score * float(weights["price_vs_similar"])
        + mrt_score * float(weights["mrt_access"])
        + competition_score * float(weights["competition_risk"])
        + quality_score * float(weights["building_quality"])
    )
    return round(total, 2)


def compute_investment_score(
    *,
    net_worth_score: float,
    cash_flow_score: float,
    net_yield_score: float,
    cash_on_cash_score: float,
    rental_evidence_score: float,
    stress_resilience_score: float,
    connectivity_age_score: float,
    weights: Mapping[str, float],
) -> float:
    """Return unrounded v3 investment score on a 0-100 scale.

    Component scores are 0-10; the result is 10 x the weighted sum so it is
    directly comparable to a 0-100 credibility score for multiplication.
    """
    validate_investment_weights(weights)
    total = (
        net_worth_score * float(weights["net_worth_5y"])
        + cash_flow_score * float(weights["net_monthly_cash_flow"])
        + net_yield_score * float(weights["net_rental_yield"])
        + cash_on_cash_score * float(weights["cash_on_cash"])
        + rental_evidence_score * float(weights["rental_evidence"])
        + stress_resilience_score * float(weights["stress_resilience"])
        + connectivity_age_score * float(weights["connectivity_age"])
    )
    return total * 10.0


def compute_adjusted_score(revised_investment_score: float, credibility_score: float) -> float:
    """Credibility-adjusted ranking score (0-100)."""
    return float(revised_investment_score) * max(0.0, min(100.0, float(credibility_score))) / 100.0


__all__ = [
    "WEIGHT_KEYS",
    "INVESTMENT_WEIGHT_KEYS",
    "PROJECT_WEIGHT_KEYS",
    "validate_weights",
    "validate_investment_weights",
    "validate_project_weights",
    "bounded_score",
    "score_cash_flow",
    "score_net_yield",
    "score_net_worth",
    "score_cash_on_cash",
    "score_stress_resilience",
    "score_rental_evidence",
    "score_connectivity_age",
    "score_rental_demand",
    "score_price_vs_similar",
    "score_mrt_access",
    "score_competition",
    "score_building_quality",
    "compute_weighted_score",
    "compute_investment_score",
    "compute_adjusted_score",
]


if __name__ == "__main__":
    sample_weights = {
        "net_cash_flow": 0.25,
        "net_rental_yield": 0.20,
        "rental_demand": 0.15,
        "price_vs_similar": 0.15,
        "mrt_access": 0.10,
        "competition_risk": 0.10,
        "building_quality": 0.05,
    }
    validate_weights(sample_weights)
    total = compute_weighted_score(
        cash_flow_score=score_cash_flow(200.0),
        net_yield_score=score_net_yield(2.5),
        rental_demand_score=score_rental_demand(15),
        price_vs_similar_score=score_price_vs_similar(500, 550),
        mrt_score=score_mrt_access(7),
        competition_score=score_competition(8),
        quality_score=score_building_quality(2019),
        weights=sample_weights,
    )
    print(f"Sample weighted score: {total} / 10")
