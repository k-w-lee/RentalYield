#!/usr/bin/env python3
"""v3 credibility-adjusted individual investment ranking.

The legacy ``total_score`` remains untouched for comparison. v3 removes the
old below-median price reward, adds the five-year net-worth metric, cash-on-
cash ROI, rental evidence quality and stress resilience, then multiplies the
revised score by the heuristics credibility score.
"""

from __future__ import annotations

from typing import Any, Mapping

import score as score_mod
import evidence as evidence_mod

_CONFIDENCE_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3}


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _min_confidence_ok(actual: str, minimum: str) -> bool:
    return _CONFIDENCE_ORDER.get(str(actual or "none").lower(), 0) >= _CONFIDENCE_ORDER.get(
        str(minimum or "medium").lower(), 2,
    )


def apply_v3_scores(rows: list[dict[str, Any]], config: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Add v3 scores/components/eligibility to scored rows in-place."""
    ranking_cfg = config.get("ranking", {})
    weights = ranking_cfg.get("weights", {})
    thresholds = ranking_cfg.get("thresholds", {})
    shortlist_cfg = config.get("shortlist", {})
    score_mod.validate_investment_weights(weights)
    min_conf = str(shortlist_cfg.get("min_rent_confidence", "medium"))
    require_credible = bool(shortlist_cfg.get("require_credible", True))
    require_positive_nw = bool(shortlist_cfg.get("require_positive_net_worth", True))
    require_active = bool(shortlist_cfg.get("require_active", True))
    gross_cap = float(shortlist_cfg.get("max_gross_yield_pct", 0.0) or 0.0)
    excluded_flags = {
        str(flag) for flag in config.get("credibility", {}).get(
            "excludes_from_default_shortlist", []
        )
    }

    for row in rows:
        if "investment_data_eligible" not in row:
            evidence_mod.qualify_row(row, config)
        if _num(row.get("monthly_rent")) is None:
            row["default_shortlist_eligible"] = "no"
            row["default_shortlist_reason"] = "no_qualified_rent_estimate"
            continue
        nw = _num(row.get("net_worth_monthly"))
        after_tax_cf = _num(row.get("recurring_after_tax_cash_flow"))
        components = {
            "net_worth_5y": score_mod.score_net_worth(
                nw, float(thresholds.get("net_worth_perfect_monthly", 500)),
            ),
            "net_monthly_cash_flow": score_mod.score_cash_flow(
                float(
                    after_tax_cf
                    if after_tax_cf is not None
                    else row.get("net_monthly_cash_flow") or 0
                ),
                float(thresholds.get("net_monthly_cash_flow_perfect", 500)),
            ),
            "net_rental_yield": score_mod.score_net_yield(
                float(row.get("net_yield_pct") or 0),
                float(thresholds.get("net_rental_yield_perfect", 3.0)),
            ),
            "cash_on_cash": score_mod.score_cash_on_cash(
                _num(row.get("cash_on_cash_return_pct")),
                float(thresholds.get("cash_on_cash_perfect", 10.0)),
            ),
            "rental_evidence": score_mod.score_rental_evidence(
                int(
                    _num(row.get("compatible_rent_count"))
                    or _num(row.get("independent_rent_count"))
                    or _num(row.get("rent_sample_count"))
                    or 0
                ),
                str(row.get("rent_confidence") or "none"),
                full_credit_count=int(thresholds.get("rental_evidence_full_count", 20)),
                confidence_scores=thresholds.get("rental_evidence_confidence_scores"),
                depth_weight=float(thresholds.get("rental_evidence_depth_weight", 0.60)),
                confidence_weight=float(thresholds.get("rental_evidence_confidence_weight", 0.40)),
            ),
            "stress_resilience": score_mod.score_stress_resilience(
                _num(row.get("stress_dscr")),
                float(thresholds.get("stress_dscr_perfect", 1.25)),
                float(thresholds.get("stress_dscr_zero", 0.75)),
            ),
            "connectivity_age": score_mod.score_connectivity_age(
                float(row.get("score_mrt_access") or 0),
                float(row.get("score_building_quality") or 0),
                mrt_weight=float(thresholds.get("connectivity_weight", 0.60)),
                age_weight=float(thresholds.get("building_age_weight", 0.40)),
            ),
        }
        revised = score_mod.compute_investment_score(
            net_worth_score=components["net_worth_5y"],
            cash_flow_score=components["net_monthly_cash_flow"],
            net_yield_score=components["net_rental_yield"],
            cash_on_cash_score=components["cash_on_cash"],
            rental_evidence_score=components["rental_evidence"],
            stress_resilience_score=components["stress_resilience"],
            connectivity_age_score=components["connectivity_age"],
            weights=weights,
        )
        credibility = float(row.get("credibility_score") or 0)
        adjusted = score_mod.compute_adjusted_score(revised, credibility)

        eligible = True
        reasons: list[str] = []
        if not bool(row.get("investment_data_eligible")):
            eligible = False
            reasons.append("investment_data_eligibility_failed")
            if row.get("eligibility_reasons"):
                reasons.extend(str(row.get("eligibility_reasons")).split("; "))
        if require_credible and row.get("credibility_eligible") != "yes":
            eligible = False
            reasons.append("credibility_not_eligible")
        if not _min_confidence_ok(str(row.get("rent_confidence") or "none"), min_conf):
            eligible = False
            reasons.append("rent_confidence_below_shortlist_threshold")
        if require_positive_nw and (nw is None or nw <= 0):
            eligible = False
            reasons.append("net_worth_not_positive")
        if require_active and str(row.get("listing_status") or "").lower() != "active":
            eligible = False
            reasons.append("not_live_active")
        if gross_cap > 0 and float(row.get("gross_yield_pct") or 0) > gross_cap:
            eligible = False
            reasons.append("gross_yield_cap_exceeded")
        if str(row.get("verification_status") or "") in {"AI_FLAGGED", "REJECTED"}:
            eligible = False
            reasons.append("verification_flagged_or_rejected")
        if str(row.get("ai_recommended_action") or "").upper() == "STOP":
            eligible = False
            reasons.append("ai_recommended_stop")
        hard_flags = {str(flag) for flag in (row.get("_hard_flags") or [])}
        if excluded_flags and hard_flags & excluded_flags:
            eligible = False
            reasons.append(
                "excluded_hard_flags:" + ",".join(sorted(hard_flags & excluded_flags))
            )

        row.update({
            "revised_investment_score": round(revised, 2),
            "adjusted_score": round(adjusted, 2),
            "net_worth_5y_score": round(components["net_worth_5y"], 2),
            "cash_flow_v3_score": round(components["net_monthly_cash_flow"], 2),
            "net_yield_v3_score": round(components["net_rental_yield"], 2),
            "cash_on_cash_score": round(components["cash_on_cash"], 2),
            "rental_evidence_score": round(components["rental_evidence"], 2),
            "stress_resilience_score": round(components["stress_resilience"], 2),
            "connectivity_age_score": round(components["connectivity_age"], 2),
            "default_shortlist_eligible": "yes" if eligible else "no",
            "default_shortlist_reason": "; ".join(dict.fromkeys(reasons)),
            "_revised_investment_score_raw": revised,
            "_adjusted_score_raw": adjusted,
        })
    return rows


def ranking_key(row: Mapping[str, Any]) -> tuple[float, float, float]:
    return (
        float(row.get("_adjusted_score_raw") or 0.0),
        float(row.get("_revised_investment_score_raw") or 0.0),
        float(row.get("total_score") or 0.0),
    )


__all__ = ["apply_v3_scores", "ranking_key"]
