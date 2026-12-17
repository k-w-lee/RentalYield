#!/usr/bin/env python3
"""Startup validation for config.yaml (v3.1).

One authoritative configuration source is used for shared eligibility
requirements.  This module rejects contradictory or out-of-range values
before any scrape or calculation starts.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Mapping

import score as score_mod
import segments as segments_mod

RENT_CONFIDENCE_LEVELS = {"none", "indicative", "low", "medium", "high"}
TAX_MODELS = {"expected_collected_rent", "full_contract_rent_conservative"}


def _section(config: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = config.get(name)
    if not isinstance(value, Mapping):
        raise ValueError(f"config.yaml section {name!r} must be a mapping")
    return value


def _number(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric, got {value!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _positive(value: Any, name: str) -> float:
    number = _number(value, name)
    if number <= 0:
        raise ValueError(f"{name} must be positive, got {number}")
    return number


def _non_negative(value: Any, name: str) -> float:
    number = _number(value, name)
    if number < 0:
        raise ValueError(f"{name} cannot be negative, got {number}")
    return number


def _percent(value: Any, name: str) -> float:
    number = _number(value, name)
    if not 0 <= number <= 100:
        raise ValueError(f"{name} must be between 0 and 100, got {number}")
    return number


def _boolean(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false, got {value!r}")
    return value


def _thresholds(config: Mapping[str, Any], section: str) -> Mapping[str, Any]:
    value = _section(config, section).get("thresholds", {})
    if not isinstance(value, Mapping):
        raise ValueError(f"{section}.thresholds must be a mapping")
    return value


def validate_config(config: Mapping[str, Any]) -> None:
    """Validate types, ranges, thresholds, contradictions and weights."""
    for section in (
        "scraper", "loan", "costs", "acquisition", "net_worth_5y",
        "credibility", "ranking", "project_ranking", "verification",
        "history", "rent", "shortlist", "scoring", "market_reference",
        "data_quality", "rent_matching", "pilot",
    ):
        _section(config, section)

    # Sale/rent scraper bounds and costs.
    scraper = _section(config, "scraper")
    _positive(scraper.get("min_price"), "scraper.min_price")
    _positive(scraper.get("max_price"), "scraper.max_price")
    if float(scraper["min_price"]) > float(scraper["max_price"]):
        raise ValueError("scraper.min_price cannot exceed scraper.max_price")
    _non_negative(scraper.get("request_delay_seconds", 0), "scraper.request_delay_seconds")
    _positive(scraper.get("max_retries", 3), "scraper.max_retries")
    _positive(scraper.get("max_keyword_pages", 5), "scraper.max_keyword_pages")
    _non_negative(
        scraper.get("max_sale_pages_per_area", 0),
        "scraper.max_sale_pages_per_area",
    )
    _non_negative(
        scraper.get("max_rent_projects", 0),
        "scraper.max_rent_projects",
    )
    _positive(scraper.get("max_rent_pages", 1), "scraper.max_rent_pages")
    _positive(
        scraper.get("adaptive_rent_max_pages", 1),
        "scraper.adaptive_rent_max_pages",
    )
    _non_negative(
        scraper.get("adaptive_rent_request_budget", 0),
        "scraper.adaptive_rent_request_budget",
    )
    _positive(scraper.get("rent_cache_ttl_days", 31), "scraper.rent_cache_ttl_days")
    if scraper.get("max_requests_per_run") is not None:
        _positive(
            scraper.get("max_requests_per_run"),
            "scraper.max_requests_per_run",
        )
    pilot = _section(config, "pilot")
    _positive(pilot.get("max_areas", 3), "pilot.max_areas")
    _positive(pilot.get("max_rent_projects", 20), "pilot.max_rent_projects")
    _positive(pilot.get("request_budget", 120), "pilot.request_budget")
    _positive(pilot.get("detail_budget", 40), "pilot.detail_budget")
    _boolean(pilot.get("allow_ai", False), "pilot.allow_ai")

    loan = _section(config, "loan")
    _percent(loan.get("down_payment_percent"), "loan.down_payment_percent")
    _positive(loan.get("tenure_years"), "loan.tenure_years")
    _non_negative(loan.get("interest_rate_percent"), "loan.interest_rate_percent")
    _non_negative(
        loan.get("stress_interest_rate_percent"), "loan.stress_interest_rate_percent"
    )

    costs = _section(config, "costs")
    for key in (
        "maintenance_fee_default_psf", "repairs_buffer_percent",
        "vacancy_buffer_percent", "tax_insurance_monthly", "agent_fee_percent",
        "tenant_placement_months_per_year",
    ):
        _non_negative(costs.get(key), f"costs.{key}")
    _percent(costs.get("repairs_buffer_percent"), "costs.repairs_buffer_percent")
    _percent(costs.get("vacancy_buffer_percent"), "costs.vacancy_buffer_percent")

    acquisition = _section(config, "acquisition")
    _percent(acquisition.get("loan_stamp_duty_percent", 0.5), "acquisition.loan_stamp_duty_percent")
    _percent(acquisition.get("legal_fee_sst_percent", 8.0), "acquisition.legal_fee_sst_percent")
    _non_negative(acquisition.get("valuation_fee", 0), "acquisition.valuation_fee")
    _non_negative(acquisition.get("misc_fees", 0), "acquisition.misc_fees")

    nw = _section(config, "net_worth_5y")
    _percent(nw.get("owner_marginal_tax_percent"), "net_worth_5y.owner_marginal_tax_percent")
    _percent(
        nw.get("sinking_fund_percent_of_maintenance"),
        "net_worth_5y.sinking_fund_percent_of_maintenance",
    )
    _non_negative(nw.get("renovation_cost_per_sqft"), "net_worth_5y.renovation_cost_per_sqft")
    _positive(nw.get("months"), "net_worth_5y.months")
    appreciation = _number(
        nw.get("property_appreciation_percent", 0.0),
        "net_worth_5y.property_appreciation_percent",
    )
    if appreciation != 0:
        raise ValueError(
            "net_worth_5y.property_appreciation_percent must be 0: the v3.1 "
            "wealth metric explicitly assumes zero appreciation. Recognise "
            "appreciation only in a separate explicitly-labelled scenario."
        )
    tax_model = str(nw.get("tax_model", "expected_collected_rent")).lower()
    if tax_model not in TAX_MODELS:
        raise ValueError(
            "net_worth_5y.tax_model must be one of " + ", ".join(sorted(TAX_MODELS))
        )

    credibility = _section(config, "credibility")
    _positive(credibility.get("min_comparables", 5), "credibility.min_comparables")
    _percent(credibility.get("area_band_pct", 20), "credibility.area_band_pct")
    _positive(
        credibility.get("min_area_per_bedroom_sqft", 150),
        "credibility.min_area_per_bedroom_sqft",
    )
    _positive(
        credibility.get("min_rental_comparables", 5),
        "credibility.min_rental_comparables",
    )
    _positive(credibility.get("stale_snapshot_days", 90), "credibility.stale_snapshot_days")
    _positive(credibility.get("robust_z_threshold", 4), "credibility.robust_z_threshold")
    _positive(credibility.get("iqr_multiplier", 1.5), "credibility.iqr_multiplier")
    _percent(
        credibility.get("bait_price_min_discount_pct", 45),
        "credibility.bait_price_min_discount_pct",
    )
    _percent(
        credibility.get("starting_price_min_discount_pct", 25),
        "credibility.starting_price_min_discount_pct",
    )
    _percent(
        credibility.get("implausible_gross_yield_pct", 15),
        "credibility.implausible_gross_yield_pct",
    )
    bands = credibility.get("price_anomaly_bands", [])
    if not isinstance(bands, list):
        raise ValueError("credibility.price_anomaly_bands must be a list")
    previous = None
    for band in bands:
        if not isinstance(band, Mapping):
            raise ValueError("each credibility.price_anomaly_band must be a mapping")
        discount = _percent(band.get("min_discount_pct"), "price_anomaly_band.min_discount_pct")
        _non_negative(band.get("penalty"), "price_anomaly_band.penalty")
        if previous is not None and discount > previous:
            raise ValueError("credibility.price_anomaly_bands must be ordered high to low")
        previous = discount

    ranking = _section(config, "ranking")
    score_mod.validate_investment_weights(ranking.get("weights", {}))
    thresholds = _thresholds(config, "ranking")
    for key in (
        "net_worth_perfect_monthly", "net_monthly_cash_flow_perfect",
        "net_rental_yield_perfect", "cash_on_cash_perfect",
        "stress_dscr_perfect", "stress_dscr_zero",
        "rental_evidence_full_count",
    ):
        _positive(thresholds.get(key), f"ranking.thresholds.{key}")
    if float(thresholds["stress_dscr_zero"]) >= float(thresholds["stress_dscr_perfect"]):
        raise ValueError(
            "ranking.thresholds.stress_dscr_zero must be below stress_dscr_perfect"
        )
    depth_weight = _number(
        thresholds.get("rental_evidence_depth_weight", 0.6),
        "ranking.thresholds.rental_evidence_depth_weight",
    )
    confidence_weight = _number(
        thresholds.get("rental_evidence_confidence_weight", 0.4),
        "ranking.thresholds.rental_evidence_confidence_weight",
    )
    if depth_weight < 0 or confidence_weight < 0 or abs(depth_weight + confidence_weight - 1) > 1e-6:
        raise ValueError("ranking rental evidence weights must be non-negative and sum to 1")
    connectivity = _number(thresholds.get("connectivity_weight", 0.6), "ranking.thresholds.connectivity_weight")
    age_weight = _number(thresholds.get("building_age_weight", 0.4), "ranking.thresholds.building_age_weight")
    if connectivity < 0 or age_weight < 0 or abs(connectivity + age_weight - 1) > 1e-6:
        raise ValueError("ranking connectivity/age weights must be non-negative and sum to 1")

    shortlist = _section(config, "shortlist")
    if "shortlist" in ranking:
        raise ValueError(
            "Use the top-level shortlist section only; ranking.shortlist is an "
            "overlapping legacy configuration source and must be removed."
        )
    _positive(shortlist.get("size"), "shortlist.size")
    confidence = str(shortlist.get("min_rent_confidence", "medium")).lower()
    if confidence not in RENT_CONFIDENCE_LEVELS:
        raise ValueError("shortlist.min_rent_confidence is invalid")
    _positive(shortlist.get("max_gross_yield_pct"), "shortlist.max_gross_yield_pct")
    _positive(shortlist.get("max_verification_checks", 1), "shortlist.max_verification_checks")
    _non_negative(shortlist.get("verification_delay_seconds", 0), "shortlist.verification_delay_seconds")

    market = _section(config, "market_reference")
    _boolean(
        market.get("use_acquisition_price_filter"),
        "market_reference.use_acquisition_price_filter",
    )
    _positive(market.get("min_same_segment_comps", 5), "market_reference.min_same_segment_comps")
    _positive(market.get("min_transaction_comps", 3), "market_reference.min_transaction_comps")
    _positive(market.get("min_external_comps", 10), "market_reference.min_external_comps")
    _positive(
        market.get("max_pages_per_area", 5),
        "market_reference.max_pages_per_area",
    )
    _positive(
        market.get("min_external_projects", 3),
        "market_reference.min_external_projects",
    )
    if float(market["min_external_projects"]) > float(market["min_external_comps"]):
        raise ValueError(
            "market_reference.min_external_projects cannot exceed min_external_comps"
        )
    _positive(
        market.get("transaction_max_age_days", 365),
        "market_reference.transaction_max_age_days",
    )
    _percent(
        market.get("small_sample_review_discount_pct", 35),
        "market_reference.small_sample_review_discount_pct",
    )
    low = _positive(
        market.get("low_cluster_reference_ratio", 0.60),
        "market_reference.low_cluster_reference_ratio",
    )
    high = _positive(
        market.get("high_cluster_reference_ratio", 1.75),
        "market_reference.high_cluster_reference_ratio",
    )
    if not (low < 1.0 < high):
        raise ValueError(
            "market_reference cluster ratios must satisfy low < 1 < high"
        )
    _percent(
        market.get("cross_segment_review_ratio", 0.50),
        "market_reference.cross_segment_review_ratio",
    )
    _percent(
        market.get("material_low_price_discount_pct", 25),
        "market_reference.material_low_price_discount_pct",
    )
    _positive(
        market.get("material_anomaly_min_supporting_comps", 3),
        "market_reference.material_anomaly_min_supporting_comps",
    )
    _positive(
        market.get("material_anomaly_min_supporting_projects", 2),
        "market_reference.material_anomaly_min_supporting_projects",
    )

    dq = _section(config, "data_quality")
    for key in (
        "max_sale_age_days", "max_rent_age_days", "max_detail_age_days",
        "max_sale_rent_date_gap_days",
    ):
        _positive(dq.get(key), f"data_quality.{key}")
    _percent(dq.get("price_disagreement_pct", 1), "data_quality.price_disagreement_pct")
    _non_negative(dq.get("price_disagreement_min_rm", 1000), "data_quality.price_disagreement_min_rm")
    _percent(
        dq.get("rent_price_disagreement_pct", 5),
        "data_quality.rent_price_disagreement_pct",
    )
    _non_negative(
        dq.get("rent_price_disagreement_min_rm", 200),
        "data_quality.rent_price_disagreement_min_rm",
    )
    if float(scraper.get("rent_cache_ttl_days", 31)) > float(
        dq.get("max_rent_age_days", 30)
    ):
        raise ValueError(
            "scraper.rent_cache_ttl_days cannot exceed "
            "data_quality.max_rent_age_days"
        )
    breaker = scraper.get("portal_access_circuit_breaker") or {}
    if not isinstance(breaker, Mapping):
        raise ValueError("scraper.portal_access_circuit_breaker must be a mapping")
    _positive(
        breaker.get("consecutive_403_threshold", 3),
        "scraper.portal_access_circuit_breaker.consecutive_403_threshold",
    )
    status_codes = breaker.get("status_codes", [403])
    if not isinstance(status_codes, list) or not status_codes:
        raise ValueError(
            "scraper.portal_access_circuit_breaker.status_codes must be a non-empty list"
        )
    for code in status_codes:
        if not isinstance(code, int) or not 100 <= code <= 599:
            raise ValueError(
                "scraper.portal_access_circuit_breaker.status_codes must be HTTP codes"
            )

    rent_matching = _section(config, "rent_matching")
    _percent(rent_matching.get("area_tolerance_pct"), "rent_matching.area_tolerance_pct")
    _percent(
        rent_matching.get("indicative_area_tolerance_pct"),
        "rent_matching.indicative_area_tolerance_pct",
    )
    if float(rent_matching["indicative_area_tolerance_pct"]) < float(
        rent_matching["area_tolerance_pct"]
    ):
        raise ValueError(
            "rent_matching.indicative_area_tolerance_pct must be at least area_tolerance_pct"
        )
    min_medium = _positive(
        rent_matching.get("min_medium_confidence_comps"),
        "rent_matching.min_medium_confidence_comps",
    )
    min_high = _positive(
        rent_matching.get("min_high_confidence_comps"),
        "rent_matching.min_high_confidence_comps",
    )
    if min_high < min_medium:
        raise ValueError(
            "rent_matching.min_high_confidence_comps must be >= min_medium_confidence_comps"
        )
    if min_medium < 2:
        raise ValueError("rent_matching.min_medium_confidence_comps must be at least 2")
    _percent(
        rent_matching.get("estimator_disagreement_pct"),
        "rent_matching.estimator_disagreement_pct",
    )
    _boolean(
        rent_matching.get("cross_bedroom_fallback_rank_eligible"),
        "rent_matching.cross_bedroom_fallback_rank_eligible",
    )
    _boolean(rent_matching.get("require_whole_unit"), "rent_matching.require_whole_unit")
    _boolean(
        rent_matching.get("require_long_term_monthly_rent"),
        "rent_matching.require_long_term_monthly_rent",
    )

    project = _section(config, "project_ranking")
    size_bands_cfg = project.get("segments", {}).get("size_bands")
    if size_bands_cfg is not None:
        if not isinstance(size_bands_cfg, list):
            raise ValueError("project_ranking.segments.size_bands must be a list")
        segments_mod.validate_size_bands([
            (
                float(band[0]) if isinstance(band, (list, tuple)) and len(band) == 2 else float("nan"),
                None if isinstance(band, (list, tuple)) and len(band) == 2 and band[1] is None
                else (float(band[1]) if isinstance(band, (list, tuple)) and len(band) == 2 else float("nan")),
            )
            for band in size_bands_cfg
        ])
    score_mod.validate_project_weights(project.get("weights", {}))
    pt = _thresholds(config, "project_ranking")
    for key in (
        "min_credible_sale_units", "min_rental_comparables", "min_independent_agents",
        "min_snapshots", "strong_snapshots", "max_unit_gross_yield_pct",
        "max_median_gross_yield_pct",
    ):
        _positive(pt.get(key), f"project_ranking.thresholds.{key}")
    if float(pt["strong_snapshots"]) < float(pt["min_snapshots"]):
        raise ValueError(
            "project_ranking.thresholds.strong_snapshots must be >= min_snapshots"
        )
    confidence = str(pt.get("min_unit_rent_confidence", "medium")).lower()
    if confidence not in RENT_CONFIDENCE_LEVELS:
        raise ValueError("project_ranking.thresholds.min_unit_rent_confidence is invalid")
    _percent(
        pt.get("min_positive_net_worth_rate_pct"),
        "project_ranking.thresholds.min_positive_net_worth_rate_pct",
    )
    share = _number(
        project.get("thresholds", {}).get("max_agent_sample_share"),
        "project_ranking.thresholds.max_agent_sample_share",
    )
    if not 0 < share <= 1:
        raise ValueError(
            "project_ranking.thresholds.max_agent_sample_share must be in (0, 1]"
        )
    _boolean(
        project.get("require_positive_median_net_worth"),
        "project_ranking.require_positive_median_net_worth",
    )
    _boolean(project.get("require_live_active"), "project_ranking.require_live_active")
    _positive(project.get("max_units_per_agent", 5), "project_ranking.max_units_per_agent")
    weights = project.get("weights", {})
    if isinstance(weights, Mapping):
        pass

    verification = _section(config, "verification")
    ai = verification.get("ai", {})
    if not isinstance(ai, Mapping):
        raise ValueError("verification.ai must be a mapping")
    _boolean(
        ai.get("auto_apply_corrected_price", False),
        "verification.ai.auto_apply_corrected_price",
    )
    detail = verification.get("detail", {})
    if not isinstance(detail, Mapping):
        raise ValueError("verification.detail must be a mapping")
    _positive(detail.get("cache_ttl_days", 30), "verification.detail.cache_ttl_days")
    _positive(detail.get("max_total_checks", 1), "verification.detail.max_total_checks")
    shares = [
        _non_negative(detail.get(key, 0), f"verification.detail.{key}")
        for key in ("promising_share", "suspicious_share", "quality_control_share")
    ]
    if any(shares) and abs(sum(shares) - 1.0) > 1e-6:
        raise ValueError(
            "verification.detail promising/suspicious/quality-control shares "
            "must sum to 1.0"
        )

    history = _section(config, "history")
    if not str(history.get("database") or "").strip():
        raise ValueError("history.database must be a non-empty path")

    rent = _section(config, "rent")
    _percent(rent.get("achieved_haircut_percent"), "rent.achieved_haircut_percent")

    scoring = _section(config, "scoring")
    score_mod.validate_weights(scoring.get("weights", {}))
    score_thresholds = _thresholds(config, "scoring")
    for key in (
        "cash_flow_perfect", "net_yield_perfect", "rental_demand_full_count",
    ):
        _positive(score_thresholds.get(key), f"scoring.thresholds.{key}")
    _positive(score_thresholds.get("building_quality_min_year"), "scoring.thresholds.building_quality_min_year")
    _positive(score_thresholds.get("building_quality_max_year"), "scoring.thresholds.building_quality_max_year")
    if float(score_thresholds["building_quality_min_year"]) > float(
        score_thresholds["building_quality_max_year"]
    ):
        raise ValueError("scoring building quality year bounds are contradictory")

    research_queue = _section(config, "research_queue")
    rq_weights = research_queue.get("weights", {})
    if not isinstance(rq_weights, Mapping):
        raise ValueError("research_queue.weights must be a mapping")
    required_weights = {
        "evidence_readiness",
        "independent_usable_sale_unit_coverage",
        "existing_compatible_evidence_availability",
        "freshness_identity_quality",
        "acquisition_budget_suitability",
    }
    if set(rq_weights) != required_weights:
        raise ValueError(
            "research_queue.weights must define exactly the five documented components"
        )
    total_weight = sum(_non_negative(v, f"research_queue.weights.{k}")
                       for k, v in rq_weights.items())
    if abs(total_weight - 1.0) > 1e-6:
        raise ValueError("research_queue.weights must sum to 1.0")
    _positive(
        research_queue.get("target_segment_count", 20),
        "research_queue.target_segment_count",
    )


def configuration_hash(config: Mapping[str, Any]) -> str:
    """Stable hash of effective configuration for snapshot comparability."""
    encoded = json.dumps(config, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


__all__ = [
    "validate_config",
    "configuration_hash",
    "RENT_CONFIDENCE_LEVELS",
    "TAX_MODELS",
]
