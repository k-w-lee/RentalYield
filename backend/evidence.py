#!/usr/bin/env python3
"""Explicit evidence states and shared investment-data qualification (v3.1).

Credibility scores are an ordering/investigation aid, not a qualification
gate.  This module answers a different question: *is the evidence sufficient
for the intended calculation?*  The answer is kept separate from investment
profitability.  A profitable-looking property with missing rent evidence is
not investment-data eligible; a cheap but fully documented property remains
opportunity eligible even when it fails the profitability ranking rules.

States
------
SUPPORTED   sufficient evidence for the intended calculation.
UNRESOLVED  possibly genuine, but the evidence is insufficient.
INVALID     evidence establishes an incompatible or materially misrepresented
            observation.

The single ``qualify_row`` function is used by individual and project
ranking, so both apply the same eligibility rules.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Mapping

import identity
import price_semantics as ps

SUPPORTED = ps.SUPPORTED
UNRESOLVED = ps.UNRESOLVED
INVALID = ps.INVALID

# Evidence levels.  Higher is not a claim of truth; it records what was
# actually retained.
SEARCH_CARD_ONLY = "SEARCH_CARD_ONLY"
LIVE_PAGE_ONLY = "LIVE_PAGE_ONLY"
DETAIL_FIELDS_MATCHED = "DETAIL_FIELDS_MATCHED"
AGENT_CONFIRMED = "AGENT_CONFIRMED"
DOCUMENT_CONFIRMED = "DOCUMENT_CONFIRMED"
EVIDENCE_LEVEL_ORDER = {
    SEARCH_CARD_ONLY: 0,
    LIVE_PAGE_ONLY: 1,
    DETAIL_FIELDS_MATCHED: 2,
    AGENT_CONFIRMED: 3,
    DOCUMENT_CONFIRMED: 4,
}
RANKABLE_EVIDENCE_LEVELS = {DETAIL_FIELDS_MATCHED, AGENT_CONFIRMED, DOCUMENT_CONFIRMED}

# Page-freshness statuses (distinct from the evidence level).
ACTIVE = "ACTIVE"
INACTIVE = "INACTIVE"
PRICE_CHANGED = "PRICE_CHANGED"
CHECK_FAILED = "CHECK_FAILED"
NOT_CHECKED = "NOT_CHECKED"
STALE = "STALE"

# Independent market-price corroboration state (separate from advertised price
# confirmation).  Only SUPPORTED permits default project/investment ranking.
PRICE_REFERENCE_SUPPORTED = "SUPPORTED"
PRICE_REFERENCE_INDICATIVE = "INDICATIVE"
PRICE_REFERENCE_INSUFFICIENT = "INSUFFICIENT"
PRICE_REFERENCE_CONTRADICTORY = "CONTRADICTORY"
PRICE_REFERENCE_STATUSES = {
    PRICE_REFERENCE_SUPPORTED, PRICE_REFERENCE_INDICATIVE,
    PRICE_REFERENCE_INSUFFICIENT, PRICE_REFERENCE_CONTRADICTORY,
}

REQUIRED_FINANCIAL_FIELDS = (
    "price", "area_sqft", "monthly_rent", "net_worth_monthly",
    "net_monthly_cash_flow", "stress_net_monthly_cash_flow",
    "gross_yield_pct", "net_yield_pct", "cash_on_cash_return_pct",
    "total_acquisition_costs", "loan_amount",
)


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"yes", "true", "1"}


def parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def age_days(value: Any, *, now: datetime | None = None) -> float | None:
    parsed = parse_time(value)
    if not parsed:
        return None
    current = now or datetime.now(timezone.utc)
    if parsed > current:
        # A future timestamp is not evidence of a fresh observation.
        return None
    return max((current - parsed).total_seconds() / 86400.0, 0.0)


def _max_time(*values: Any) -> str:
    parsed = [(parse_time(v), str(v)) for v in values if v]
    parsed = [(p, raw) for p, raw in parsed if p]
    if not parsed:
        return ""
    return max(parsed, key=lambda item: item[0])[1]


def _first_time(*values: Any) -> str:
    for value in values:
        if value:
            return str(value)
    return ""


def evidence_level(row: Mapping[str, Any]) -> str:
    explicit = str(
        row.get("evidence_level") or row.get("verification_level") or ""
    ).upper()
    if explicit in {DOCUMENT_CONFIRMED, AGENT_CONFIRMED}:
        return explicit
    if _bool(row.get("document_confirmed")):
        return DOCUMENT_CONFIRMED
    if _bool(row.get("agent_confirmed")):
        return AGENT_CONFIRMED
    detail_fields_matched = _bool(row.get("detail_fields_matched"))
    states = _detail_field_states(row)
    if states:
        # Explicit field-level states are authoritative.  Missing mandatory
        # attributes prevent DETAIL_FIELDS_MATCHED even if a stale flag says
        # otherwise.
        detail_fields_matched = _mandatory_detail_fields_matched(states)
    if detail_fields_matched:
        return DETAIL_FIELDS_MATCHED
    if explicit == DETAIL_FIELDS_MATCHED:
        # Never trust a legacy DETAIL_FIELDS_MATCHED label without a positive
        # fields-matched boolean/state set.
        detail_fields_matched = False
    if str(row.get("listing_status") or "").lower() == "active" or str(
        row.get("detail_status") or ""
    ).lower() == "active":
        return LIVE_PAGE_ONLY
    return SEARCH_CARD_ONLY


def _detail_field_states(row: Mapping[str, Any]) -> dict[str, Any]:
    states = row.get("detail_field_states")
    if isinstance(states, Mapping):
        return dict(states)
    raw = row.get("detail_field_states_json")
    if isinstance(raw, str) and raw.strip():
        try:
            import json
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def _mandatory_detail_fields_matched(states: Mapping[str, Any]) -> bool:
    mandatory = (
        "observed_listing_id", "canonical_project_identity", "geographic_identity",
        "transaction_type", "whole_unit_price_semantics", "currency", "price",
        "floor_area", "area_unit", "bedrooms", "layout_unit_type", "detail_status",
    )
    for field in mandatory:
        item = states.get(field)
        if not isinstance(item, Mapping):
            return False
        if str(item.get("state") or "").upper() not in {"MATCHED", "NOT_APPLICABLE"}:
            return False
    return not any(
        isinstance(item, Mapping)
        and str(item.get("state") or "").upper() == "MISMATCHED"
        for item in states.values()
    )


def detail_observation_time(row: Mapping[str, Any]) -> str:
    return _first_time(
        row.get("detail_fetched_at"), row.get("detail_verified_at"),
        row.get("verification_checked_at"),
    )


def freshness_status(row: Mapping[str, Any], config: Mapping[str, Any],
                     *, now: datetime | None = None) -> str:
    cfg = config.get("data_quality", {})
    detail_age = age_days(detail_observation_time(row), now=now)
    max_detail_age = float(cfg.get("max_detail_age_days", 14))
    level = evidence_level(row)
    explicit = str(row.get("verification_freshness_status") or "").upper()
    if explicit in {INACTIVE, CHECK_FAILED, PRICE_CHANGED}:
        return explicit
    status = str(row.get("listing_status") or row.get("detail_status") or "").lower()
    if status in {"inactive", "removed", "not_found"}:
        return INACTIVE
    if status == "price_changed":
        return PRICE_CHANGED
    if status in {"check_failed", "timeout", "http_403", "captcha", "blocked", "parser_error"}:
        return CHECK_FAILED
    if status == "active":
        if detail_age is None:
            return NOT_CHECKED
        if detail_age > max_detail_age:
            return STALE
        return ACTIVE
    return NOT_CHECKED


def effective_sale_observation(row: Mapping[str, Any], config: Mapping[str, Any],
                               *, now: datetime | None = None) -> str:
    """Latest *individual* sale observation supported by retained evidence.

    A fresh, fields-matched detail page can refresh the individual listing's
    observation time.  It does not refresh the project or geographic market
    snapshot and never changes the original ``sale_scraped_at`` value.
    """
    sale = _first_time(row.get("sale_scraped_at"), row.get("source_observed_at"))
    cfg = config.get("data_quality", {})
    max_detail_age = float(cfg.get("max_detail_age_days", 14))
    detail_time = detail_observation_time(row)
    if (
        evidence_level(row) in RANKABLE_EVIDENCE_LEVELS
        and detail_time
        and freshness_status(row, config, now=now) == ACTIVE
    ):
        detail_age = age_days(detail_time, now=now)
        if detail_age is not None and detail_age <= max_detail_age:
            return _max_time(sale, detail_time)
    return sale


def _identity_status(row: Mapping[str, Any]) -> str:
    explicit = str(row.get("project_identity_status") or "").upper()
    if explicit in {SUPPORTED, UNRESOLVED, INVALID}:
        return explicit
    if _bool(row.get("project_identity_ambiguous")) or str(
        row.get("project_identity_status") or ""
    ).upper() == "AMBIGUOUS":
        return INVALID
    canonical = str(row.get("canonical_project_id") or "")
    if canonical and not canonical.startswith("unknown::") and not canonical.endswith("::unknown"):
        return SUPPORTED
    project = str(row.get("project_name") or "").strip()
    state = str(row.get("state") or "").strip()
    if project and state:
        return SUPPORTED
    if project:
        return UNRESOLVED
    return INVALID


def _semantic_status(row: Mapping[str, Any]) -> str:
    if row.get("price_semantic_type") or row.get("price_semantic_status"):
        return ps.semantic_status_for_row(row)
    return ps.semantic_status_for_row(row)


def _compatible_rent_count(row: Mapping[str, Any]) -> int:
    for key in ("compatible_rent_count", "independent_compatible_rent_count",
                "rent_sample_count", "independent_rent_count"):
        value = _num(row.get(key))
        if value is not None:
            return int(max(value, 0))
    return 0


def _independent_rent_count(row: Mapping[str, Any]) -> int:
    for key in ("independent_rent_count", "independent_compatible_rent_count",
                "compatible_rent_count", "rent_sample_count"):
        value = _num(row.get(key))
        if value is not None:
            return int(max(value, 0))
    return 0


def _rent_eligible(row: Mapping[str, Any], config: Mapping[str, Any]) -> bool:
    explicit = row.get("rent_estimate_eligible")
    if explicit not in (None, "") and not _bool(explicit):
        return False
    confidence = str(row.get("rent_confidence") or "none").lower()
    threshold = str(
        config.get("project_ranking", {}).get("thresholds", {}).get(
            "min_unit_rent_confidence", "medium"
        )
    ).lower()
    order = {"none": 0, "indicative": 1, "low": 2, "medium": 3, "high": 4}
    if order.get(confidence, 0) < order.get(threshold, 3):
        return False
    minimum = int(config.get("rent_matching", {}).get("min_medium_confidence_comps", 3))
    return _compatible_rent_count(row) >= minimum


def _detail_matches(row: Mapping[str, Any]) -> bool:
    if _bool(row.get("detail_fields_matched")):
        return True
    level = evidence_level(row)
    return level in RANKABLE_EVIDENCE_LEVELS


def _finite_financials(row: Mapping[str, Any]) -> list[str]:
    missing: list[str] = []
    for key in REQUIRED_FINANCIAL_FIELDS:
        value = row.get(key)
        if value in (None, ""):
            # Stress/wealth fields may legitimately be absent for a cash
            # purchase; the core fields are still required.
            if key in {"stress_net_monthly_cash_flow", "net_worth_monthly"}:
                missing.append(key)
            else:
                missing.append(key)
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            missing.append(key)
            continue
        if not math.isfinite(number):
            missing.append(key)
    return missing


def financial_invariant_reasons(
    row: Mapping[str, Any], config: Mapping[str, Any],
) -> list[str]:
    """Return financial reconciliation failures for a would-be qualified row."""
    reasons: list[str] = []
    annual_rent = _num(row.get("annual_rent"))
    price = _num(row.get("price"))
    gross = _num(row.get("gross_yield_pct"))
    if annual_rent is not None and price and price > 0 and gross is not None:
        expected = annual_rent / price * 100.0
        if abs(expected - gross) > 0.05:
            reasons.append("gross_yield_identity_mismatch")
    months = float(
        config.get("net_worth_5y", {}).get("months", 60)
    )
    cumulative = _num(row.get("cumulative_wealth_creation_5y"))
    average = _num(row.get("average_monthly_wealth_creation_5y"))
    if cumulative is not None and average is not None:
        if abs(cumulative - average * months) > 0.01:
            reasons.append("wealth_creation_identity_mismatch")
    residual = _num(row.get("wealth_creation_reconciliation_residual"))
    if residual is not None and residual > 0.01:
        reasons.append("wealth_creation_reconciliation_failed")
    down = _num(row.get("down_payment"))
    acquisition = _num(row.get("total_acquisition_costs"))
    renovation = _num(row.get("renovation_furnishing_costs"))
    total_initial = _num(row.get("total_initial_cash_invested_including_renovation"))
    if None not in (down, acquisition, renovation, total_initial):
        expected_initial = float(down) + float(acquisition) + float(renovation)
        if abs(expected_initial - float(total_initial)) > 0.01:
            reasons.append("invested_capital_denominator_mismatch")
    tax_model = str(row.get("tax_model") or "").strip()
    configured_tax_model = str(
        config.get("net_worth_5y", {}).get("tax_model", "")
    ).strip()
    if tax_model and configured_tax_model and tax_model != configured_tax_model:
        reasons.append("tax_model_not_configured_mode")
    vacancy = _num(row.get("monthly_vacancy"))
    monthly_rent = _num(row.get("monthly_rent"))
    vacancy_pct = _num(
        config.get("costs", {}).get("vacancy_buffer_percent")
    )
    if vacancy is not None and monthly_rent and vacancy_pct is not None:
        expected_vacancy = monthly_rent * vacancy_pct / 100.0
        if abs(vacancy - expected_vacancy) > max(1.0, expected_vacancy * 0.01):
            reasons.append("vacancy_model_mismatch")
    return reasons


def price_reference_status(
    row: Mapping[str, Any], config: Mapping[str, Any],
) -> tuple[str, list[str]]:
    """Return independent market-price corroboration state and reasons.

    Advertised-price confirmation (``price_evidence_status``) is a different
    question from whether an independent reference population supports the
    price.  A same-project median cannot validate itself; material low-price
    anomalies and suspicious clusters need stronger independent corroboration.
    Insufficient corroboration is not a fraud finding.
    """
    reasons: list[str] = []
    if _bool(row.get("unit_price_conflict")) or _bool(row.get("_unit_price_conflict")):
        return PRICE_REFERENCE_CONTRADICTORY, ["unit_price_conflict"]
    if str(row.get("verification_freshness_status") or "").upper() == PRICE_CHANGED:
        return PRICE_REFERENCE_CONTRADICTORY, ["unresolved_price_change"]
    if _bool(row.get("reference_conflict")):
        return PRICE_REFERENCE_CONTRADICTORY, [
            "conflicting_transaction_and_asking_references"
        ]

    market = config.get("market_reference", {})
    min_same = int(market.get("min_same_segment_comps", 5))
    min_external = int(market.get("min_external_comps", 10))
    min_projects = int(market.get("min_external_projects", 3))
    min_transactions = int(market.get("min_transaction_comps", 3))
    material_low_pct = float(market.get("material_low_price_discount_pct", 25.0))
    supporting_min = int(market.get("material_anomaly_min_supporting_comps", 3))
    supporting_projects_min = int(
        market.get("material_anomaly_min_supporting_projects", 2)
    )

    basis = str(row.get("reference_basis") or "INSUFFICIENT").upper()
    kind = str(row.get("reference_evidence_kind") or "asking_price").lower()
    insufficient = bool(row.get("reference_insufficient")) or basis in {
        "INSUFFICIENT", "REFERENCE_INSUFFICIENT",
    }
    external_n = int(_num(row.get("external_comparable_count")) or 0)
    external_projects = int(_num(row.get("external_project_count")) or 0)
    transaction_n = int(_num(row.get("transaction_comparable_count")) or 0)
    supporting_n = int(_num(row.get("supporting_external_count")) or 0)
    supporting_projects = int(
        _num(row.get("supporting_external_project_count")) or 0
    )
    comparable_count = int(_num(row.get("comparable_count")) or 0)
    anomaly = _num(row.get("price_anomaly_pct"))
    material_low = bool(
        row.get("small_sample_review_triggered")
        or row.get("cluster_review")
        or (anomaly is not None and anomaly >= material_low_pct)
    )
    detail_supported = evidence_level(row) in {
        DETAIL_FIELDS_MATCHED, AGENT_CONFIRMED, DOCUMENT_CONFIRMED,
    }
    transaction_ready = (
        kind == "transaction"
        and transaction_n >= min_transactions
        and not insufficient
        and basis == "SAME_PROJECT_TRANSACTION"
    )
    external_ready = bool(
        external_n >= min_external and external_projects >= min_projects
    )
    same_project_ready = (
        basis == "SAME_PROJECT_ASKING"
        and comparable_count >= min_same
        and not insufficient
    )

    if transaction_ready:
        return PRICE_REFERENCE_SUPPORTED, []
    if material_low:
        # Material low-price anomaly / suspicious cluster: a same-project
        # median (even six internally consistent units) may not validate
        # itself.  Require independent observations near the subject price (or
        # transaction evidence) together with identity-confirming detail
        # evidence.  A high external benchmark by itself only confirms that
        # the price is anomalous; it does not corroborate the anomaly as real.
        if row.get("cluster_review") and not detail_supported:
            reasons.append("suspicious_cluster_requires_detail_evidence")
            return PRICE_REFERENCE_INSUFFICIENT, reasons
        if (
            detail_supported
            and supporting_n >= supporting_min
            and supporting_projects >= supporting_projects_min
        ):
            return PRICE_REFERENCE_SUPPORTED, [
                "independent_low_price_corroboration"
            ]
        reasons.append("material_low_price_requires_stronger_corroboration")
        return PRICE_REFERENCE_INSUFFICIENT, reasons
    if external_ready:
        return PRICE_REFERENCE_SUPPORTED, ["independent_external_asking_sample"]
    if same_project_ready:
        # Same-project asking observations remain a useful indicative
        # reference, but they are not an independent market population and
        # cannot alone satisfy default project/investment ranking.
        return PRICE_REFERENCE_INSUFFICIENT, ["same_project_asking_not_independent"]
    if basis == "SAME_PROJECT_ASKING" and negligible_anomaly(anomaly):
        # A same-project asking sample below the minimum is still only
        # indicative, not independent corroboration.
        return PRICE_REFERENCE_INDICATIVE, ["same_project_sample_below_minimum"]
    if basis == "SMALL_SAMPLE_INDICATIVE":
        return PRICE_REFERENCE_INDICATIVE, ["small_sample_indicative_only"]
    if basis == "NEARBY_PROJECT_ASKING":
        reasons.append("independent_external_sample_below_minimum")
    elif not basis or basis == "INSUFFICIENT":
        reasons.append("no_independent_reference")
    else:
        reasons.append(f"reference_basis_{basis.lower()}")
    return PRICE_REFERENCE_INSUFFICIENT, reasons


def negligible_anomaly(anomaly: float | None) -> bool:
    return anomaly is None or abs(float(anomaly)) < 5.0


def _structural_integrity(row: Mapping[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    price = _num(row.get("price"))
    area = _num(row.get("area_sqft"))
    if price is None or price <= 0:
        reasons.append("price_missing_or_non_positive")
    if area is None or area <= 0:
        reasons.append("area_missing_or_non_positive")
    elif not (100.0 <= area <= 20_000.0):
        reasons.append("area_out_of_sanity_range")
    area_unit = str(row.get("area_unit_status") or "").lower()
    if area is not None and area_unit in {"", "unknown", "unresolved"}:
        reasons.append("area_measurement_unit_unresolved")
    elif area is not None and area_unit not in {"sqft", "sqm_converted", "converted_sqm"}:
        reasons.append("area_measurement_unit_invalid")
    bedrooms = _num(row.get("bedrooms"))
    bedroom_status = str(row.get("bedrooms_status") or "").lower()
    if bedrooms is None or not math.isfinite(bedrooms) or float(bedrooms) < 0:
        reasons.append("bedroom_count_missing_or_invalid")
    elif not float(bedrooms).is_integer():
        reasons.append("bedroom_count_non_integral")
    elif bedroom_status not in {"known", "studio", ""}:
        reasons.append("bedroom_count_semantics_unresolved")
    property_type = str(row.get("property_type") or "").strip().lower()
    allowed_types = {
        "apartment", "condominium", "condo", "flat", "service residence",
        "serviced residence", "serviced apartment",
    }
    if property_type not in allowed_types:
        reasons.append("whole_unit_property_type_unresolved")
    if str(row.get("layout_type") or "").lower() in {
        "room", "room_or_partial", "partial", "parking", "storage", "car_park",
    }:
        reasons.append("non_whole_unit_layout")
    if price is not None and area is not None and price > 0 and area > 0:
        psf = price / area
        if not math.isfinite(psf) or psf < 10.0 or psf > 10_000.0:
            reasons.append("price_psf_out_of_sanity_range")
    status = _semantic_status(row)
    if status == INVALID:
        reasons.append("semantic_price_invalid")
    if status == UNRESOLVED:
        reasons.append("semantic_price_unresolved")
    if str(row.get("price_semantic_type") or "") in {
        ps.DEPOSIT, ps.BOOKING_FEE, ps.MONTHLY_INSTALMENT, ps.MONTHLY_RENT,
        ps.ROOM_OR_PARTIAL_SHARE,
    }:
        reasons.append("non_whole_unit_price_semantics")
    transaction_type = str(row.get("transaction_type") or "").upper()
    transaction_ok = transaction_type in {"SUBSALE", "NEW_LAUNCH"}
    if not transaction_ok:
        reasons.append("transaction_type_unresolved")
    return (not reasons), reasons


def _opportunity_base_ok(row: Mapping[str, Any]) -> tuple[bool, list[str]]:
    """Minimum integrity for an investigation-only opportunity.

    Unknown measurement units, unresolved price semantics and unknown
    transaction type make a row unqualified for ranking, but they do not make
    it invalid.  Those rows belong in the unresolved opportunity watchlist.
    """
    reasons: list[str] = []
    price = _num(row.get("price"))
    area = _num(row.get("area_sqft"))
    if price is None or price <= 0:
        reasons.append("price_missing_or_non_positive")
    if area is None or area <= 0:
        reasons.append("area_missing_or_non_positive")
    elif not (100.0 <= area <= 20_000.0):
        reasons.append("area_out_of_sanity_range")
    if price is not None and area is not None and price > 0 and area > 0:
        psf = price / area
        if not math.isfinite(psf) or psf < 10.0 or psf > 10_000.0:
            reasons.append("price_psf_out_of_sanity_range")
    status = _semantic_status(row)
    if status == INVALID:
        reasons.append("semantic_price_invalid")
    if str(row.get("price_semantic_type") or "") in {
        ps.DEPOSIT, ps.BOOKING_FEE, ps.MONTHLY_INSTALMENT, ps.MONTHLY_RENT,
        ps.ROOM_OR_PARTIAL_SHARE,
    }:
        reasons.append("non_whole_unit_price_semantics")
    return (not reasons), reasons


def qualify_row(
    row: dict[str, Any], config: Mapping[str, Any], *, now: datetime | None = None,
) -> dict[str, Any]:
    """Compute and attach all evidence/eligibility fields to one sale row.

    The function is intentionally independent of investment scores.  Returns
    the same row (mutated) for convenient chaining.
    """
    dq = config.get("data_quality", {})
    pr = config.get("project_ranking", {})
    thresholds = pr.get("thresholds", {})
    max_sale_age = float(dq.get("max_sale_age_days", 30))
    max_rent_age = float(dq.get("max_rent_age_days", 30))
    max_detail_age = float(dq.get("max_detail_age_days", 14))
    max_gap = float(dq.get("max_sale_rent_date_gap_days", 30))
    max_unit_yield = float(thresholds.get("max_unit_gross_yield_pct", 15.0))
    min_rental_comps = int(thresholds.get("min_rental_comparables", 5))
    min_unit_rent_comps = int(
        config.get("rent_matching", {}).get("min_medium_confidence_comps", 3)
    )

    identity_status = _identity_status(row)
    semantic_status = _semantic_status(row)
    price = _num(row.get("price"))
    structural_ok, structural_reasons = _structural_integrity(row)
    opportunity_ok, opportunity_reasons = _opportunity_base_ok(row)
    transaction_ok = str(row.get("transaction_type") or "").upper() in {
        "SUBSALE", "NEW_LAUNCH",
    }
    level = evidence_level(row)
    fresh = freshness_status(row, config, now=now)
    reference_status, reference_reasons = price_reference_status(row, config)
    sale_obs = effective_sale_observation(row, config, now=now)
    sale_age = age_days(sale_obs, now=now)
    rent_obs = _first_time(
        row.get("rent_observed_at"), row.get("rent_data_as_of"),
        row.get("rent_scraped_at"),
    )
    rent_age = age_days(rent_obs, now=now)
    detail_age = age_days(detail_observation_time(row), now=now)
    gap: float | None = None
    if sale_obs and rent_obs:
        sale_time = parse_time(sale_obs)
        rent_time = parse_time(rent_obs)
        if sale_time and rent_time:
            gap = abs((sale_time - rent_time).total_seconds()) / 86400.0

    reasons: list[str] = []
    reasons.extend(structural_reasons)
    if identity_status != SUPPORTED:
        reasons.append(f"project_identity_{identity_status.lower()}")
    if semantic_status == UNRESOLVED:
        reasons.append("price_evidence_unresolved")
    if semantic_status == INVALID:
        reasons.append("price_evidence_invalid")
    if level not in RANKABLE_EVIDENCE_LEVELS:
        reasons.append(f"evidence_level_{level.lower()}")
    if fresh not in {ACTIVE}:
        reasons.append(f"verification_freshness_{fresh.lower()}")
    if reference_status != PRICE_REFERENCE_SUPPORTED:
        reasons.append(f"price_reference_{reference_status.lower()}")
    if sale_age is None or sale_age > max_sale_age:
        reasons.append("sale_observation_stale")
    if rent_age is None or rent_age > max_rent_age:
        reasons.append("rent_observation_stale")
    if gap is None or gap > max_gap:
        reasons.append("sale_rent_observation_gap")
    if detail_age is None or detail_age > max_detail_age:
        reasons.append("detail_observation_stale")
    if not _rent_eligible(row, config):
        reasons.append("rent_estimate_not_qualified")
    compatible = _compatible_rent_count(row)
    independent = _independent_rent_count(row)
    if compatible < min_unit_rent_comps:
        reasons.append("compatible_rent_sample_insufficient")
    if independent < min_unit_rent_comps:
        reasons.append("independent_rent_sample_insufficient")
    gross_yield = _num(row.get("gross_yield_pct"))
    if gross_yield is not None and max_unit_yield > 0 and gross_yield > max_unit_yield:
        reasons.append("unit_gross_yield_cap_exceeded")
    missing_financials = _finite_financials(row)
    if missing_financials:
        reasons.append("financial_fields_missing:" + ",".join(missing_financials))
    reasons.extend(financial_invariant_reasons(row, config))
    material = _bool(row.get("material_review_required")) or bool(
        row.get("_material_review_reasons")
    )
    if material:
        reasons.append("material_review_required")
    hard_flags = row.get("_hard_flags") or []
    if hard_flags:
        reasons.append("hard_evidence_flags:" + ",".join(str(x) for x in hard_flags))
    if str(row.get("credibility_eligible") or "yes").lower() not in {"yes", "true", "1"}:
        reasons.append("credibility_not_eligible")
    if str(row.get("verification_status") or "") in {"AI_FLAGGED", "REJECTED"}:
        reasons.append("verification_rejected_or_flagged")

    data_integrity_valid = bool(
        structural_ok
        and identity_status == SUPPORTED
        and semantic_status == SUPPORTED
        and transaction_ok
        and str(row.get("credibility_eligible") or "yes").lower()
        in {"yes", "true", "1"}
    )
    opportunity_eligible = bool(
        opportunity_ok
        and identity_status == SUPPORTED
        and semantic_status != INVALID
        and not hard_flags
    )
    price_reference_eligible = bool(
        structural_ok
        and identity_status == SUPPORTED
        and semantic_status == SUPPORTED
        and transaction_ok
        and reference_status != PRICE_REFERENCE_CONTRADICTORY
        and level in {SEARCH_CARD_ONLY, LIVE_PAGE_ONLY, DETAIL_FIELDS_MATCHED,
                      AGENT_CONFIRMED, DOCUMENT_CONFIRMED}
        and (sale_age is not None and sale_age <= max_sale_age)
        and fresh not in {INACTIVE, CHECK_FAILED, PRICE_CHANGED}
        and not hard_flags
    )
    rent_ok = _rent_eligible(row, config) and compatible >= min_unit_rent_comps
    investment_data_eligible = bool(
        data_integrity_valid
        and opportunity_eligible
        and rent_ok
        and independent >= min_unit_rent_comps
        and level in RANKABLE_EVIDENCE_LEVELS
        and fresh == ACTIVE
        and reference_status == PRICE_REFERENCE_SUPPORTED
        and not material
        and not hard_flags
        and not reasons
    )
    project_rank_eligible = bool(
        investment_data_eligible
        and not _bool(row.get("project_identity_ambiguous"))
        and independent >= min_unit_rent_comps
    )

    price_status = "INVALID"
    price_numeric_ok = bool(
        price is not None and price > 0
    )
    if semantic_status == SUPPORTED and identity_status == SUPPORTED and price_numeric_ok:
        price_status = "CONFIRMED" if level in RANKABLE_EVIDENCE_LEVELS and fresh == ACTIVE else "SUPPORTED"
    elif semantic_status == UNRESOLVED:
        price_status = "UNRESOLVED"

    row.update({
        "data_integrity_valid": data_integrity_valid,
        "semantic_price_status": semantic_status,
        "project_identity_status": identity_status,
        "opportunity_eligible": opportunity_eligible,
        "price_reference_eligible": price_reference_eligible,
        "price_evidence_status": price_status,
        "price_reference_status": reference_status,
        "price_reference_reasons": "; ".join(dict.fromkeys(reference_reasons)),
        "rent_estimate_eligible": rent_ok,
        "investment_data_eligible": investment_data_eligible,
        "project_rank_eligible": project_rank_eligible,
        "material_review_required": material,
        "verification_freshness_status": fresh,
        "evidence_level": level,
        "verification_level": level,
        "eligibility_reasons": "; ".join(dict.fromkeys(reasons)),
        "_eligibility_reason_list": list(dict.fromkeys(reasons)),
        "sale_observation_age_days": round(sale_age, 2) if sale_age is not None else None,
        "rent_observation_age_days": round(rent_age, 2) if rent_age is not None else None,
        "detail_observation_age_days": round(detail_age, 2) if detail_age is not None else None,
        "sale_rent_observation_gap_days": round(gap, 2) if gap is not None else None,
        "compatible_rent_count": compatible,
        "independent_rent_count": independent,
    })
    return row


def qualify_rows(
    rows: list[dict[str, Any]], config: Mapping[str, Any], *, now: datetime | None = None,
) -> list[dict[str, Any]]:
    for row in rows:
        qualify_row(row, config, now=now)
    return rows


def audit_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    """A compact, stable projection for data-integrity audit exports."""
    keys = (
        "listing_id", "project_name", "canonical_project_id",
        "canonical_unit_id", "listing_url", "url", "state", "area_name",
        "price", "area_sqft", "area_unit_status", "bedrooms",
        "bedrooms_raw", "bedrooms_status", "bathrooms",
        "price_semantic_type", "price_semantic_status", "price_qualifier",
        "payment_frequency", "currency", "raw_price_primary",
        "raw_price_fallback", "raw_price_display", "price_field_path",
        "parser_version", "source_payload_hash", "source_observed_at",
        "price_parser_reasons", "sale_scraped_at", "rent_scraped_at",
        "project_identity_status", "data_integrity_valid",
        "transaction_type", "transaction_type_status",
        "opportunity_eligible", "price_reference_eligible",
        "price_evidence_status", "rent_estimate_eligible",
        "price_reference_status", "price_reference_reasons",
        "reference_conflict", "reference_conflict_reason",
        "detail_outcome", "detail_fields_matched",
        "detail_missing_fields", "detail_mismatch_fields",
        "investment_data_eligible", "project_rank_eligible",
        "material_review_required", "verification_status",
        "verification_freshness_status", "evidence_level",
        "eligibility_reasons", "risk_level", "risk_reasons",
        "comparable_count", "comparable_price", "price_anomaly_pct",
        "reference_basis", "reference_confidence",
        "external_comparable_count", "external_project_count",
        "supporting_external_count", "supporting_external_project_count",
        "reference_excluded_ids", "reference_exclusion_reasons",
        "reference_source_population", "reference_source_search_purposes",
        "reference_source_acquisition_count",
        "reference_source_dedicated_count",
        "reference_source_transaction_count",
        "reference_source_historical_count",
        "reference_source_unrestricted_coverage",
        "reference_source_budget_filter_status",
        "reference_source_observation_age_min_days",
        "reference_source_observation_age_max_days",
        "cluster_ratio", "cluster_independent_expected_psf",
        "cross_bedroom_ratio",
        "rent_confidence", "compatible_rent_count", "independent_rent_count",
        "rent_basis", "rent_exclusion_reason", "rent_exclusion_codes",
        "rent_evidence_gaps", "rent_evidence_gap_codes",
        "matched_rent_listing_ids",
        "matched_rent_unit_ids", "rent_estimate_eligible",
        "gross_yield_pct", "net_yield_pct", "net_worth_monthly",
        "unscored_reason", "listing_status", "live_price",
        "material_review_reasons",
    )
    out = {}
    for key in keys:
        value = row.get(key)
        if isinstance(value, (list, tuple, dict)):
            value = "; ".join(str(x) for x in value) if not isinstance(value, dict) else str(value)
        out[key] = value
    out["url"] = out.get("url") or out.get("listing_url")
    return out


__all__ = [
    "SUPPORTED", "UNRESOLVED", "INVALID",
    "SEARCH_CARD_ONLY", "LIVE_PAGE_ONLY", "DETAIL_FIELDS_MATCHED",
    "AGENT_CONFIRMED", "DOCUMENT_CONFIRMED",
    "ACTIVE", "INACTIVE", "PRICE_CHANGED", "CHECK_FAILED", "NOT_CHECKED",
    "STALE", "RANKABLE_EVIDENCE_LEVELS",
    "PRICE_REFERENCE_SUPPORTED", "PRICE_REFERENCE_INDICATIVE",
    "PRICE_REFERENCE_INSUFFICIENT", "PRICE_REFERENCE_CONTRADICTORY",
    "PRICE_REFERENCE_STATUSES", "price_reference_status",
    "qualify_row", "qualify_rows", "audit_fields",
    "evidence_level", "freshness_status", "effective_sale_observation",
    "age_days", "parse_time",
]
