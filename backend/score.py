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


__all__ = [
    "WEIGHT_KEYS",
    "validate_weights",
    "score_cash_flow",
    "score_net_yield",
    "score_rental_demand",
    "score_price_vs_similar",
    "score_mrt_access",
    "score_competition",
    "score_building_quality",
    "compute_weighted_score",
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
