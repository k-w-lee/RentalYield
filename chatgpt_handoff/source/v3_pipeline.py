#!/usr/bin/env python3
"""v3 orchestration: credibility, selective verification, snapshots, ranking."""

from __future__ import annotations

import json
import logging
import hashlib
import sqlite3
from typing import Any, Mapping

import analysis_columns as analysis
import config_validation
import credibility
import evidence as evidence_mod
import history as history_mod
import identity
import loan as loan_mod
import project_ranking
import ranking_v3
import verification

log = logging.getLogger(__name__)


def _maintenance_psf(row: Mapping[str, Any], config: Mapping[str, Any]) -> float:
    costs_cfg = config.get("costs", {})
    mapping = costs_cfg.get("maintenance_fee_psf_by_type") or {}
    property_type = str(row.get("property_type") or "")
    if property_type:
        for key, value in mapping.items():
            if str(key).lower() == property_type.lower():
                return float(value)
    return float(costs_cfg.get("maintenance_fee_default_psf", 0.35))


def apply_reliable_ai_price(
    row: dict[str, Any], config: Mapping[str, Any], *, new_price: float,
) -> bool:
    """Recalculate financial fields after a supported AI price correction.

    This is only called for an AI REAL response whose confidence clears the
    configured threshold and whose evidence includes source URLs. The original
    asking price is retained.
    """
    if not new_price or new_price <= 0:
        return False
    if row.get("monthly_rent") is None:
        return False
    try:
        if row.get("price") is not None and abs(
            float(row.get("price")) - float(new_price)
        ) <= max(1.0, float(new_price) * 0.001):
            return False
    except (TypeError, ValueError):
        pass
    loan_cfg = config.get("loan", {})
    costs_cfg = config.get("costs", {})
    acquisition_cfg = config.get("acquisition", {})
    monthly_rent = float(row["monthly_rent"])
    area_sqft = float(row.get("area_sqft") or 0)
    if area_sqft <= 0:
        return False
    maintenance_psf = float(row.get("maintenance_psf") or _maintenance_psf(row, config))
    sinking_pct = float(
        config.get("net_worth_5y", {}).get(
            "sinking_fund_percent_of_maintenance", 10.0
        )
    )
    renovation_psf = float(
        config.get("net_worth_5y", {}).get("renovation_cost_per_sqft", 30.0)
    )
    renovation_cost = area_sqft * renovation_psf
    cash = loan_mod.net_monthly_cash_flow(
        monthly_rent=monthly_rent,
        purchase_price=float(new_price),
        down_payment_pct=float(loan_cfg.get("down_payment_percent", 10)),
        annual_rate_pct=float(loan_cfg.get("interest_rate_percent", 4.1)),
        tenure_years=int(loan_cfg.get("tenure_years", 35)),
        area_sqft=area_sqft,
        maintenance_psf=maintenance_psf,
        repairs_pct=float(costs_cfg.get("repairs_buffer_percent", 5.0)),
        vacancy_pct=float(costs_cfg.get("vacancy_buffer_percent", 8.33)),
        tax_insurance_monthly=float(costs_cfg.get("tax_insurance_monthly", 150.0)),
        agent_fee_pct=float(costs_cfg.get("agent_fee_percent", 0.0)),
        tenant_placement_months_per_year=float(
            costs_cfg.get("tenant_placement_months_per_year", 0.0)
        ),
        stress_annual_rate_pct=float(loan_cfg.get("stress_interest_rate_percent", 5.1)),
        acquisition_config=acquisition_cfg,
        sinking_fund_percent_of_maintenance=sinking_pct,
        renovation_cost=renovation_cost,
    )
    row.setdefault("price_original", row.get("price"))
    row["price"] = float(new_price)
    row["psf"] = round(float(new_price) / area_sqft, 2)
    row["maintenance_psf"] = maintenance_psf
    mapping = {
        "monthly_maintenance": "monthly_maintenance",
        "monthly_repairs": "monthly_repairs",
        "monthly_vacancy": "monthly_vacancy",
        "monthly_tax_insurance": "monthly_tax_insurance",
        "monthly_agent_fee": "monthly_agent_fee",
        "monthly_tenant_placement": "monthly_tenant_placement",
        "down_payment": "down_payment",
        "loan_amount": "loan_amount",
        "monthly_loan": "monthly_loan_repayment",
        "monthly_operating_costs": "monthly_operating_costs",
        "total_monthly_costs": "total_monthly_costs",
        "net_monthly_cash_flow": "net_monthly_cash_flow",
        "monthly_noi": "monthly_noi",
        "annual_rent": "annual_rent",
        "annual_noi": "annual_noi",
        "gross_yield_pct": "gross_yield_pct",
        "net_yield_pct": "net_yield_pct",
        "cash_on_cash_return_pct": "cash_on_cash_return_pct",
        "dscr": "dscr",
        "cash_invested": "cash_invested",
        "transfer_stamp_duty": "transfer_stamp_duty",
        "loan_stamp_duty": "loan_stamp_duty",
        "spa_legal_fee": "spa_legal_fee",
        "loan_legal_fee": "loan_legal_fee",
        "valuation_fee": "valuation_fee",
        "misc_acquisition_fees": "misc_acquisition_fees",
        "total_acquisition_costs": "total_acquisition_costs",
        "interest_rate_pct": "interest_rate_pct",
        "stress_interest_rate_pct": "stress_interest_rate_pct",
        "stress_monthly_loan_repayment": "stress_monthly_loan_repayment",
        "stress_net_monthly_cash_flow": "stress_net_monthly_cash_flow",
        "stress_dscr": "stress_dscr",
        "monthly_sinking_fund": "monthly_sinking_fund",
        "cash_invested_excluding_renovation": "cash_invested_excluding_renovation",
        "cash_on_cash_return_pct_legacy": "cash_on_cash_return_pct_legacy",
        "net_monthly_cash_flow_excluding_sinking": "net_monthly_cash_flow_excluding_sinking",
        "net_monthly_cash_flow_including_sinking": "net_monthly_cash_flow_including_sinking",
        "net_yield_pct_excluding_sinking": "net_yield_pct_excluding_sinking",
        "monthly_operating_costs_includes_sinking": "monthly_operating_costs_includes_sinking",
    }
    for target, source in mapping.items():
        row[target] = cash.get(source)
    row["price_corrected_by_ai"] = "yes"
    row["requires_manual_verification"] = "yes"
    row["material_review_required"] = True
    row["proposed_price_status"] = "VALIDATED"
    notes = str(row.get("data_notes") or "")
    row["data_notes"] = (
        f"{notes}; AI-provided supported price RM{float(new_price):,.0f} "
        "(original price retained)"
    ).strip("; ")
    analysis.add_analysis_columns(row, config)
    return True


def _persist_validated_price(
    state_db: str, row: dict[str, Any], result: Mapping[str, Any],
    detail: Mapping[str, Any] | None, config: Mapping[str, Any],
) -> None:
    """Persist a validated effective price while retaining the original.

    The source ``price`` column becomes the effective price only after the
    matching detail evidence has been validated.  Raw advertised values
    remain in the raw_* columns and the original price is retained.
    """
    listing_id = row.get("listing_id")
    if listing_id is None:
        return
    original = row.get("price_original")
    verified_at = (
        (detail or {}).get("fetched_at")
        or history_mod.utc_now()
    )
    row["price_correction_status"] = "VALIDATED"
    row["price_correction_reason"] = str(
        row.get("proposed_price_validation_reason") or ""
    )
    row["price_correction_verified_at"] = verified_at
    row["price_correction_evidence_hash"] = str(
        (detail or {}).get("content_hash") or ""
    )
    try:
        conn = sqlite3.connect(state_db)
        try:
            with conn:
                conn.execute(
                    """UPDATE sale_listings SET
                       price = ?, price_original = COALESCE(price_original, ?),
                       price_corrected_by_ai = 'yes',
                       price_correction_status = 'VALIDATED',
                       price_correction_reason = ?,
                       price_correction_verified_at = ?,
                       price_correction_evidence_hash = ?,
                       price_semantic_type = 'WHOLE_UNIT_ASK',
                       price_semantic_status = 'SUPPORTED',
                       parser_version = ?
                       WHERE listing_id = ?""",
                    (
                        row.get("price"),
                        original if original is not None else row.get("price"),
                        row.get("price_correction_reason", ""),
                        verified_at,
                        row.get("price_correction_evidence_hash", ""),
                        "3.1.0+detail_validated",
                        listing_id,
                    ),
                )
        finally:
            conn.close()
    except sqlite3.Error:
        # A unit test or offline caller may not have a sale_listings table;
        # the in-memory row already carries the validated decision.
        pass


def _rent_counts(rent_db: str) -> dict[str, int]:
    conn = sqlite3.connect(rent_db)
    try:
        return {
            str(name): int(count or 0)
            for name, count in conn.execute(
                "SELECT project_name, listing_count FROM rent_project_stats"
            )
        }
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()


def _merge_ai_detail_cache(
    rows: list[dict[str, Any]], candidates: list[dict[str, Any]],
    details: Mapping[str, Mapping[str, Any]], history_db: str, config: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    ttl = int(config.get("verification", {}).get("detail", {}).get("cache_ttl_days", 30))
    out = dict(details)
    for row in candidates:
        key = str(row.get("listing_id"))
        if key in out:
            continue
        cached = history_mod.cached_detail(history_db, row.get("listing_id"), ttl)
        if cached:
            out[key] = verification.cached_detail_payload(cached)
    return out


def _audit_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        penalties = row.get("_risk_penalties") or {}
        out.append({
            "listing_id": row.get("listing_id"),
            "project_name": row.get("project_name"),
            "canonical_project_id": row.get("canonical_project_id"),
            "canonical_unit_id": row.get("canonical_unit_id"),
            "url": row.get("url"),
            "listing_title": row.get("listing_title") or row.get("project_name"),
            "headline": row.get("listing_headline") or row.get("detail_headline") or "",
            "listing_description": row.get("listing_description") or "",
            "listing_badges": row.get("listing_badges") or "",
            "listing_price": row.get("price"),
            "rent_estimate": row.get("monthly_rent"),
            "credibility_score": row.get("credibility_score"),
            "risk_level": row.get("risk_level"),
            "risk_reasons": row.get("risk_reasons"),
            "hard_flags": "; ".join(row.get("_hard_flags") or []),
            "comparable_price": row.get("comparable_price"),
            "comparable_psf": row.get("comparable_psf"),
            "comparable_count": row.get("comparable_count"),
            "price_anomaly_pct": row.get("price_anomaly_pct"),
            "net_worth_monthly": row.get("net_worth_monthly"),
            "penalty_hard": penalties.get("hard"),
            "penalty_price": penalties.get("price_anomaly"),
            "penalty_hype": penalties.get("hype_group"),
            "penalty_uncertainty": penalties.get("uncertainty_group"),
            "penalty_consistency": penalties.get("consistency_group"),
            "penalty_duplicate": penalties.get("duplicate"),
            "credibility_eligible": row.get("credibility_eligible"),
            "requires_manual_verification": row.get("requires_manual_verification"),
            "verification_status": row.get("verification_status"),
            "verification_source": row.get("verification_source"),
            "verification_checked_at": row.get("verification_checked_at"),
            "detail_fetched_at": row.get("detail_fetched_at"),
            "detail_status": row.get("detail_status"),
            "detail_http_status": row.get("detail_http_status"),
            "listing_status": row.get("listing_status"),
            "live_price": row.get("live_price"),
            "ai_called": row.get("ai_called"),
            "ai_cache_hit": row.get("ai_cache_hit"),
            "ai_model": row.get("ai_model"),
            "ai_classification": row.get("ai_classification"),
            "ai_confidence": row.get("ai_confidence"),
            "ai_red_flags": row.get("ai_red_flags"),
            "ai_evidence": row.get("ai_evidence"),
            "ai_corrected_price": row.get("ai_corrected_price"),
            "ai_source_urls": row.get("ai_source_urls"),
            "ai_recommended_action": row.get("ai_recommended_action"),
            "ai_error": row.get("ai_error"),
            "revised_investment_score": row.get("revised_investment_score"),
            "adjusted_score": row.get("adjusted_score"),
            "default_shortlist_eligible": row.get("default_shortlist_eligible"),
            "unscored_reason": row.get("unscored_reason"),
            "price_semantic_type": row.get("price_semantic_type"),
            "price_semantic_status": row.get("price_semantic_status"),
            "price_qualifier": row.get("price_qualifier"),
            "transaction_type": row.get("transaction_type"),
            "transaction_type_status": row.get("transaction_type_status"),
            "raw_price_primary": row.get("raw_price_primary"),
            "raw_price_fallback": row.get("raw_price_fallback"),
            "raw_price_display": row.get("raw_price_display"),
            "price_field_path": row.get("price_field_path"),
            "parser_version": row.get("parser_version"),
            "source_payload_hash": row.get("source_payload_hash"),
            "source_observed_at": row.get("source_observed_at"),
            "area_unit_status": row.get("area_unit_status"),
            "bedrooms_raw": row.get("bedrooms_raw"),
            "bedrooms_status": row.get("bedrooms_status"),
            "data_integrity_valid": row.get("data_integrity_valid"),
            "semantic_price_status": row.get("semantic_price_status"),
            "project_identity_status": row.get("project_identity_status"),
            "opportunity_eligible": row.get("opportunity_eligible"),
            "price_reference_eligible": row.get("price_reference_eligible"),
            "price_evidence_status": row.get("price_evidence_status"),
            "price_reference_status": row.get("price_reference_status"),
            "price_reference_reasons": row.get("price_reference_reasons"),
            "reference_conflict": row.get("reference_conflict"),
            "reference_conflict_reason": row.get("reference_conflict_reason"),
            "detail_outcome": row.get("detail_outcome"),
            "detail_fields_matched": row.get("detail_fields_matched"),
            "detail_missing_fields": row.get("detail_missing_fields"),
            "detail_mismatch_fields": row.get("detail_mismatch_fields"),
            "rent_estimate_eligible": row.get("rent_estimate_eligible"),
            "investment_data_eligible": row.get("investment_data_eligible"),
            "project_rank_eligible": row.get("project_rank_eligible"),
            "material_review_required": row.get("material_review_required"),
            "material_review_reasons": row.get("material_review_reasons"),
            "verification_freshness_status": row.get("verification_freshness_status"),
            "evidence_level": row.get("evidence_level"),
            "eligibility_reasons": row.get("eligibility_reasons"),
            "reference_basis": row.get("reference_basis"),
            "reference_confidence": row.get("reference_confidence"),
            "reference_excluded_ids": row.get("reference_excluded_ids"),
            "reference_exclusion_reasons": row.get("reference_exclusion_reasons"),
            "small_sample_review_triggered": row.get("small_sample_review_triggered"),
            "cluster_review": row.get("cluster_review"),
            "compatible_rent_count": row.get("compatible_rent_count"),
            "independent_rent_count": row.get("independent_rent_count"),
            "rent_basis": row.get("rent_basis"),
            "rent_confidence": row.get("rent_confidence"),
            "rent_sample_count": row.get("rent_sample_count"),
            "rent_exclusion_reason": row.get("rent_exclusion_reason"),
            "matched_rent_listing_ids": row.get("matched_rent_listing_ids"),
            "matched_rent_unit_ids": row.get("matched_rent_unit_ids"),
            "proposed_price": row.get("proposed_price"),
            "proposed_price_status": row.get("proposed_price_status"),
            "proposed_price_validation_reason": row.get("proposed_price_validation_reason"),
            "price_corrected_by_ai": row.get("price_corrected_by_ai"),
            "expected_collected_rent": row.get("expected_collected_rent"),
            "recurring_after_tax_cash_flow": row.get("recurring_after_tax_cash_flow"),
            "average_monthly_wealth_creation_5y": row.get("average_monthly_wealth_creation_5y"),
            "cumulative_wealth_creation_5y": row.get("cumulative_wealth_creation_5y"),
            "outstanding_loan_after_5y": row.get("outstanding_loan_after_5y"),
            "wealth_creation_reconciliation_residual": row.get(
                "wealth_creation_reconciliation_residual"
            ),
            "stress_after_tax_cash_flow": row.get("stress_after_tax_cash_flow"),
            "tax_model": row.get("tax_model"),
        })
    return out


SUSPICIOUS_FIELDS = [
    "listing_id", "project_name", "address", "state", "area_name", "price", "psf",
    "area_sqft", "bedrooms", "bathrooms", "monthly_rent", "listing_agent",
    "credibility_score", "risk_level", "risk_reasons", "hard_flags",
    "comparable_price", "comparable_psf", "comparable_count", "price_anomaly_pct",
    "penalty_price", "penalty_hype", "penalty_uncertainty", "penalty_consistency",
    "penalty_duplicate", "credibility_eligible", "requires_manual_verification",
    "verification_status", "verification_source", "verification_checked_at",
    "listing_status", "live_price", "url", "risk_evidence", "ai_classification",
    "ai_confidence", "ai_red_flags", "ai_evidence", "ai_recommended_action",
    "price_semantic_type", "price_semantic_status", "price_qualifier",
    "semantic_price_status", "project_identity_status", "price_evidence_status",
    "reference_basis", "reference_confidence", "reference_exclusion_reasons",
    "small_sample_review_triggered", "cluster_review", "material_review_required",
    "material_review_reasons", "evidence_level", "verification_freshness_status",
    "compatible_rent_count", "independent_rent_count", "rent_estimate_eligible",
    "proposed_price", "proposed_price_status", "source_payload_hash",
]


def _suspicious_rows(audit: list[dict[str, Any]], rows_by_id: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    suspicious = []
    for audit_row in audit:
        row = rows_by_id.get(str(audit_row.get("listing_id")))
        if not row:
            continue
        anomaly = row.get("price_anomaly_pct")
        risk = str(row.get("risk_level") or "").upper()
        if not (
            risk in {"MEDIUM", "HIGH", "CRITICAL"}
            or row.get("credibility_eligible") != "yes"
            or (anomaly is not None and float(anomaly) >= 15)
            or int(row.get("_duplicate_group_size") or 0) > 1
        ):
            continue
        evidence = row.get("_risk_evidence_obj")
        if not evidence:
            try:
                evidence = json.loads(row.get("risk_evidence") or "{}")
            except Exception:
                evidence = {}
        item = dict(audit_row)
        item["risk_evidence"] = json.dumps(
            evidence, ensure_ascii=False, separators=(",", ":"),
        )
        for key in ("hard_flags",):
            item[key] = audit_row.get(key) or ""
        suspicious.append(item)
    risk_order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
    suspicious.sort(key=lambda r: (
        risk_order.get(str(r.get("risk_level") or "").upper(), 9),
        -float(r.get("price_anomaly_pct") or 0),
        float(r.get("credibility_score") or 0),
        str(r.get("project_name") or ""),
        str(r.get("listing_id") or ""),
    ))
    return suspicious


def _max_field(rows: list[dict[str, Any]], *keys: str) -> str:
    values = []
    for row in rows:
        for key in keys:
            value = row.get(key)
            if value:
                values.append(str(value))
                break
    return max(values) if values else ""


def _evidence_coverage(
    all_rows: list[dict[str, Any]], config: Mapping[str, Any], mode: str,
) -> str:
    if str(mode).upper() in {"RESCORE", "RESCORE_ONLY"}:
        return "CALCULATION_ONLY"
    if str(mode).upper() == "PILOT":
        return "PILOT_ONLY"
    dq = config.get("data_quality", {})
    sale_watermark = _max_field(all_rows, "sale_scraped_at", "source_observed_at")
    rent_watermark = _max_field(
        all_rows, "rent_observed_at", "rent_data_as_of", "rent_scraped_at"
    )
    sale_age = evidence_mod.age_days(sale_watermark)
    rent_age = evidence_mod.age_days(rent_watermark)
    if sale_age is None or sale_age > float(dq.get("max_sale_age_days", 30)):
        return "STALE_SALE_SNAPSHOT"
    if rent_age is None or rent_age > float(dq.get("max_rent_age_days", 30)):
        return "STALE_RENT_SNAPSHOT"
    if not any(row.get("investment_data_eligible") for row in all_rows):
        return "INSUFFICIENT_QUALIFIED_EVIDENCE"
    return "ADEQUATE"


def _hash_values(values: list[str]) -> str:
    cleaned = sorted({str(value) for value in values if str(value)})
    if not cleaned:
        return ""
    return hashlib.sha256("\n".join(cleaned).encode("utf-8")).hexdigest()


def observation_identity(rows: list[dict[str, Any]]) -> dict[str, str]:
    """Identity of the *collected* sale and rent observations, not the run."""
    sale_values: list[str] = []
    rent_values: list[str] = []
    payload_values: list[str] = []
    for row in rows:
        sale_time = (
            row.get("sale_scraped_at") or row.get("source_observed_at") or ""
        )
        sale_id = row.get("listing_id")
        sale_values.append(
            "|".join(str(value or "") for value in (
                sale_id, sale_time, row.get("source_payload_hash"),
                row.get("canonical_unit_id"),
            ))
        )
        if row.get("source_payload_hash"):
            payload_values.append(str(row.get("source_payload_hash")))
        rent_time = (
            row.get("rent_observed_at") or row.get("rent_data_as_of")
            or row.get("rent_scraped_at") or ""
        )
        matched = row.get("matched_rent_listing_ids") or ""
        if isinstance(matched, (list, tuple)):
            matched_ids = [str(item) for item in matched]
        else:
            matched_ids = [
                part.strip() for part in str(matched).split(";") if part.strip()
            ]
        if matched_ids:
            rent_values.append(
                "|".join([str(rent_time)] + sorted(matched_ids))
            )
    sale_hash = _hash_values(sale_values)
    rent_hash = _hash_values(rent_values)
    combined = _hash_values([sale_hash, rent_hash])
    return {
        "sale_observation_ids_hash": sale_hash,
        "rent_observation_ids_hash": rent_hash,
        "observation_ids_hash": combined,
        "source_data_hash": _hash_values(payload_values + rent_values),
    }


def collection_completeness(state_db: str) -> str:
    """Summarise explicit coverage states rather than using one max timestamp."""
    try:
        conn = sqlite3.connect(state_db)
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scrape_state'"
            ).fetchone()
            if not exists:
                return "UNKNOWN"
            rows = conn.execute(
                "SELECT coverage_status, COUNT(*) FROM scrape_state "
                "WHERE listing_type = 'sale' GROUP BY coverage_status"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return "UNKNOWN"
    counts = {str(status or "").upper(): int(count or 0) for status, count in rows}
    total = sum(counts.values())
    if total == 0:
        return "NO_SALE_COVERAGE"
    complete = counts.get("COMPLETE", 0) + counts.get("CONFIRMED_ZERO_RESULT", 0)
    if complete == total:
        return "COMPLETE"
    parts = [f"completed={complete}/{total}"]
    for key in ("CAPPED", "FAILED", "PARTIAL", "IN_PROGRESS"):
        if counts.get(key):
            parts.append(f"{key.lower()}={counts[key]}")
    return "PARTIAL:" + ",".join(parts)


REFERENCE_AUDIT_FIELDS = [
    "listing_id", "project_name", "canonical_project_id", "canonical_unit_id",
    "state", "area_name", "bedrooms", "area_sqft", "price", "psf",
    "reference_basis", "reference_confidence", "reference_evidence_kind",
    "comparable_count", "raw_comparable_count", "retained_comparable_count",
    "same_project_comparable_count", "external_comparable_count",
    "external_project_count", "transaction_comparable_count",
    "supporting_external_count", "supporting_external_project_count",
    "comparable_price", "comparable_psf", "price_anomaly_pct",
    "indicative_anomaly_pct", "small_sample_review_triggered",
    "cluster_review", "reference_insufficient", "reference_status",
    "cluster_ratio", "cluster_independent_expected_psf",
    "cluster_segment_median_psf", "cross_bedroom_ratio",
    "cross_bedroom_diagnostic",
    "reference_conflict", "reference_conflict_reason",
    "asking_reference_basis", "asking_comparable_psf",
    "transaction_comparable_psf",
    "comp_unit_ids", "comp_listing_ids", "reference_excluded_ids",
    "reference_exclusion_reasons", "sale_scraped_at",
    "price_semantic_status", "price_reference_status", "evidence_level",
]


def _reference_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        out.append({key: row.get(key) for key in REFERENCE_AUDIT_FIELDS})
    return out


RENTAL_AUDIT_FIELDS = [
    "listing_id", "project_name", "canonical_project_id", "bedrooms",
    "area_sqft", "monthly_rent", "raw_median_asking_rent",
    "estimated_asking_rent", "estimated_contract_rent", "rent_haircut_pct",
    "rent_basis", "rent_confidence", "rent_sample_count",
    "compatible_rent_count", "independent_rent_count", "rent_psf",
    "area_adjusted_asking_rent", "estimator_disagreement",
    "estimator_disagreement_pct", "rent_estimate_eligible",
    "rent_exclusion_reason", "matched_rent_listing_ids",
    "matched_rent_unit_ids", "matched_area_min", "matched_area_max",
    "matched_bedrooms", "rent_dispersion", "rent_dispersion_basis",
    "rental_term_status", "rental_frequency", "rental_tenancy_evidence",
    "rent_observation_age", "rent_data_as_of",
    "layout_unknown_count", "furnishing_unknown_count",
    "property_type_unknown_count", "layout_assumption_disclosed",
    "indicative_area_expanded_asking_rent", "indicative_area_expanded_count",
    "cross_bedroom_indicative_asking_rent", "cross_bedroom_indicative_count",
    "gross_yield_pct", "price", "sale_scraped_at",
]


def _rental_audit_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        if row.get("compatible_rent_count") is None and row.get("rent_confidence") is None:
            continue
        out.append({key: row.get(key) for key in RENTAL_AUDIT_FIELDS})
    return out


def _opportunity_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Unresolved opportunities retained for investigation, never ranked."""
    out = []
    for row in rows:
        if not row.get("opportunity_eligible"):
            continue
        if row.get("project_rank_eligible") or row.get("investment_data_eligible"):
            continue
        out.append(row)
    out.sort(key=lambda row: (
        str(row.get("project_name") or ""),
        float(row.get("price") or 0.0),
        str(row.get("listing_id") or ""),
    ))
    return out


def _rejected_sale_rows(state_db: str) -> list[dict[str, Any]]:
    try:
        conn = sqlite3.connect(state_db)
        conn.row_factory = sqlite3.Row
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sale_rejected_listings'"
            ).fetchone()
            if not exists:
                return []
            return [dict(row) for row in conn.execute(
                "SELECT * FROM sale_rejected_listings ORDER BY scraped_at DESC, listing_id DESC"
            )]
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def _load_reference_rows(state_db: str) -> list[dict[str, Any]]:
    """Load separately stored market-reference observations, if any.

    These are reference-population members, never acquisition candidates or
    shortlist rows.  Rows retain their source semantics; no value is
    fabricated when the reference table is empty.
    """
    try:
        conn = sqlite3.connect(state_db)
        conn.row_factory = sqlite3.Row
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='sale_reference_listings'"
            ).fetchone()
            if not exists:
                return []
            rows = [dict(row) for row in conn.execute(
                "SELECT * FROM sale_reference_listings"
            )]
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    loaded: list[dict[str, Any]] = []
    for row in rows:
        row["listing_url"] = row.get("listing_url") or ""
        row["url"] = row.get("listing_url") or ""
        row["sale_scraped_at"] = row.get("scraped_at") or ""
        meta = {}
        try:
            if row.get("listing_meta_json"):
                meta = json.loads(row["listing_meta_json"])
        except Exception:
            meta = {}
        title = str(
            meta.get("listing_title") or meta.get("project_title_raw")
            or row.get("project_name") or ""
        )
        row["listing_title"] = title
        project_id = row.get("canonical_project_id") or identity.canonical_project_id(
            row.get("project_name", ""), row.get("state", ""),
            source_project_id=row.get("source_project_id"),
        )
        row["canonical_project_id"] = project_id
        unit_token = identity.extract_unit_token(title, row.get("address"))
        row["unit_token"] = unit_token
        if not row.get("canonical_unit_id"):
            row["canonical_unit_id"] = identity.canonical_unit_id(
                project_id, row.get("bedrooms"), row.get("bathrooms"),
                row.get("area_sqft"), row.get("price"),
                listing_id=row.get("listing_id"), unit_token=unit_token,
            )
        row["_reference_only"] = True
        loaded.append(row)
    return loaded


def process_v3(
    scored: list[dict[str, Any]], unscored: list[dict[str, Any]],
    config: Mapping[str, Any], *, state_db: str, rent_db: str,
    history_db: str, scraper: Any = None,
    verify_shortlist: bool = False, rescore_only: bool = False,
    run_id: str | None = None, snapshot_date: str | None = None,
    started_at: str | None = None, mode: str = "full",
    collection_generation: str = "",
    collection_scope: str = "",
) -> dict[str, Any]:
    """Run the deterministic-first v3.1 layer and persist an observation."""
    all_rows = scored + unscored
    snapshot_date = snapshot_date or history_mod.snapshot_date_today()
    run_id = run_id or history_mod.new_run_id()
    if rescore_only and str(mode).upper() not in {"RESCORE", "RESCORE_ONLY"}:
        mode = "RESCORE_ONLY"
    for row in scored:
        row["_is_scored"] = True
    for row in unscored:
        row["_is_scored"] = False

    for row in all_rows:
        if not row.get("unit_token"):
            row["unit_token"] = identity.extract_unit_token(
                row.get("listing_title"), row.get("listing_headline"),
                row.get("listing_description"), row.get("address"),
            )
    history_mod.resolve_units(history_db, all_rows, snapshot_date)
    log.info("v3.1: resolved %s units", len(all_rows))
    reference_rows = _load_reference_rows(state_db)

    # Restore fresh cached detail evidence before any network call.  This is
    # what makes --rescore-only deterministic and offline: original evidence
    # timestamps are preserved and expired cache rows do not qualify.
    details: dict[str, dict[str, Any]] = verification.restore_cached_details(
        all_rows, history_db, config,
    )
    log.info("v3.1: restored %s cached detail records", len(details))
    credibility.evaluate_listings(
        all_rows, config, details_by_id=details, reference_rows=reference_rows,
    )
    log.info("v3.1: preliminary credibility/reference complete")
    ranking_v3.apply_v3_scores(scored, config)

    do_details = bool(verify_shortlist) or bool(
        config.get("verification", {}).get("detail", {}).get("enabled", True)
        and not rescore_only
    )
    detail_counts = {
        "checked": len(details), "active": 0, "inactive": 0, "fetch_failed": 0,
    }
    detail_request_stats: dict[str, Any] = {}
    for detail in details.values():
        status = str(detail.get("status") or "fetch_failed")
        detail_counts[status] = detail_counts.get(status, 0) + 1
    corrections_applied = 0
    if do_details and scraper is not None:
        detail_budget = min(
            int(
                config.get("shortlist", {}).get("max_verification_checks", 300)
            ),
            int(
                config.get("verification", {}).get("detail", {}).get(
                    "max_total_checks", 300
                )
            ),
        )
        scraper_budget = getattr(scraper, "budget", None)
        if scraper_budget is not None:
            detail_budget = min(
                detail_budget, int(getattr(scraper_budget, "remaining", 0))
            )
        candidates = verification.select_detail_candidates(
            all_rows, config,
            max_total=max(0, detail_budget),
        )
        log.info("Stage 2: inspecting %s promising/suspicious detail pages", len(candidates))
        fetched = verification.fetch_details(
            all_rows, candidates, scraper, config, history_db,
            stats=detail_request_stats,
            max_requests=max(0, detail_budget),
        )
        details.update(fetched)
        verification.apply_detail_results(all_rows, details)
        detail_counts = {
            "checked": len(details), "active": 0, "inactive": 0, "fetch_failed": 0,
        }
        for detail in details.values():
            status = str(detail.get("status") or "fetch_failed")
            detail_counts[status] = detail_counts.get(status, 0) + 1
        # Detail text can reveal auction/room/mismatch evidence, so recompute
        # all deterministic risk fields after the new evidence arrives.
        credibility.evaluate_listings(
            all_rows, config, details_by_id=details, reference_rows=reference_rows,
        )
        ranking_v3.apply_v3_scores(scored, config)
        log.info("Stage 2 detail summary: %s", detail_counts)

        # Stage 3: DeepSeek only for ambiguous, financially attractive
        # candidates.  Its output is never automatically an effective price.
        ai_client = verification.DeepSeekClient(config, history_db)
        if ai_client.available:
            ai_candidates = verification.select_ai_candidates(
                scored, config,
                max_candidates=int(
                    config.get("verification", {}).get("ai", {}).get(
                        "max_candidates_per_run",
                        config.get("verification", {}).get("ai", {}).get(
                            "max_calls_per_run", 20,
                        ),
                    )
                ),
            )
            web = verification.WebSearchClient(config, history_db)
            ai_details = _merge_ai_detail_cache(
                all_rows, ai_candidates, details, history_db, config,
            )
            log.info(
                "Stage 3: %s ambiguous candidates eligible for DeepSeek "
                "(budget %s calls)", len(ai_candidates), ai_client.budget.max_calls,
            )
            for row in ai_candidates:
                listing_id = str(row.get("listing_id"))
                detail = ai_details.get(listing_id)
                web_results: list[dict[str, Any]] = []
                if web.available:
                    queries = [
                        f'"{row.get("project_name")}" auction lelong',
                        f'"{row.get("project_name")}" "{row.get("price")}" sale',
                    ]
                    for query in queries:
                        web_results.extend(web.search(query))
                result = ai_client.call(
                    row, detail, content_hash=(detail or {}).get("content_hash"),
                    web_results=web_results or None,
                )
                verification.apply_ai_result(row, result, config)
                validated, reason = verification.validate_price_correction(
                    row, result, detail, config,
                )
                row["proposed_price_validation_reason"] = reason
                if validated:
                    row["proposed_price_status"] = "VALIDATED"
                    changed = apply_reliable_ai_price(
                        row, config,
                        new_price=float(result.get("corrected_price_if_supported")),
                    )
                    if changed:
                        corrections_applied += 1
                        row["price_semantic_type"] = "WHOLE_UNIT_ASK"
                        row["price_semantic_status"] = "SUPPORTED"
                        row["price_qualifier"] = "asking"
                        row["price_field_path"] = "detail.price"
                        row["price_evidence_status"] = "CONFIRMED"
                        row["_ai_price_correction_accepted"] = True
                        _persist_validated_price(
                            state_db, row, result, detail, config,
                        )
                elif not row.get("proposed_price_status"):
                    row["proposed_price_status"] = "AI_PROPOSED_UNVERIFIED"
            ranking_v3.apply_v3_scores(scored, config)
        else:
            log.info("Stage 3 skipped: DeepSeek API key not configured.")
    elif verify_shortlist:
        log.warning(
            "Stage 2 skipped: no HTTP scraper available (rescore-only without network?)"
        )

    # Final deterministic pass rebuilds every reference population after any
    # accepted price correction and after final detail evidence.
    log.info("v3.1: starting final credibility/reference pass")
    credibility.evaluate_listings(
        all_rows, config, details_by_id=details, reference_rows=reference_rows,
    )
    log.info("v3.1: final credibility/reference complete")
    for row in all_rows:
        if (
            row.get("_ai_price_correction_accepted")
            or str(row.get("price_corrected_by_ai") or "").lower() in {"yes", "true", "1"}
            or str(row.get("price_correction_status") or "").upper() == "VALIDATED"
        ):
            row["material_review_required"] = True
            reasons = list(row.get("_material_review_reasons") or [])
            reasons.append("ai_price_correction_accepted")
            row["_material_review_reasons"] = list(dict.fromkeys(reasons))
            row["material_review_reasons"] = "; ".join(row["_material_review_reasons"])
            row["requires_manual_verification"] = "yes"
    # Rebuild every financial/prompt field from the final evidence state
    # *before* qualification, ranking and project aggregation so all exports
    # use the same final calculation state.
    for row in all_rows:
        if row.get("_is_scored"):
            analysis.add_analysis_columns(row, config)
        else:
            analysis.add_analysis_columns(
                row, config,
                missing_reason=row.get("unscored_reason", "insufficient data"),
            )
    log.info("v3.1: final financial analysis columns rebuilt")
    evidence_mod.qualify_rows(all_rows, config)
    ranking_v3.apply_v3_scores(scored, config)
    log.info("v3.1: evidence qualification and ranking complete")
    for row in unscored:
        row["default_shortlist_eligible"] = "no"
    for row in all_rows:
        if row.get("_is_scored"):
            analysis.refresh_prompt(row, config)
        else:
            analysis.refresh_prompt(
                row, config,
                missing_reason=row.get("unscored_reason", "insufficient data"),
            )

    shortlist_size = int(config.get("shortlist", {}).get("size", 20))
    eligible = [
        row for row in scored
        if row.get("default_shortlist_eligible") == "yes"
    ]
    eligible.sort(key=ranking_v3.ranking_key, reverse=True)
    shortlist = eligible[:shortlist_size]

    # Segment-first aggregation, then the project's strongest qualifying
    # segment.  History is applied to segments so a mix of bedroom segments
    # never shares a performance series.
    current_month = snapshot_date[:7]
    segment_rows = project_ranking.build_segment_metrics(
        all_rows, config, snapshot_date,
    )
    log.info("v3.1: segment metrics complete (%s segments)", len(segment_rows))
    prior_segments = [
        row for row in history_mod.segment_history(history_db, qualifying_only=True)
        if str(row.get("snapshot_month")) < current_month
    ]
    segment_rows = project_ranking.apply_history_to_projects(
        segment_rows, prior_segments, config, current_month,
    )
    log.info("v3.1: segment history applied")
    segment_rows = project_ranking.rank_segment_rows(segment_rows)
    projects = project_ranking.build_project_metrics_from_segments(
        segment_rows, all_rows, config, snapshot_date,
    )
    projects = project_ranking.rank_project_rows(projects)
    log.info("v3.1: project aggregation complete (%s projects)", len(projects))

    configuration_hash = config_validation.configuration_hash(config)
    evidence_coverage = _evidence_coverage(all_rows, config, mode)
    sale_watermark = _max_field(
        all_rows, "sale_scraped_at", "source_observed_at"
    )
    rent_watermark = _max_field(
        all_rows, "rent_observed_at", "rent_data_as_of", "rent_scraped_at"
    )
    mode_upper = str(mode).upper()
    identity_hashes = observation_identity(all_rows)
    completeness = collection_completeness(state_db)
    latest_observation = history_mod.latest_observation_run(
        history_db, qualifying_only=True,
    )
    previously_observed_sale_hash = str(
        (latest_observation or {}).get("sale_observation_ids_hash") or ""
    )
    sale_evidence_changed = bool(
        identity_hashes.get("sale_observation_ids_hash")
        and identity_hashes.get("sale_observation_ids_hash")
        != previously_observed_sale_hash
    )
    rent_evidence_present = bool(identity_hashes.get("rent_observation_ids_hash"))
    qualifying_history_observation = bool(
        mode_upper in {"FULL_REFRESH", "FULL"}
        and evidence_coverage not in {
            "STALE_SALE_SNAPSHOT", "STALE_RENT_SNAPSHOT",
            "INSUFFICIENT_QUALIFIED_EVIDENCE", "CALCULATION_ONLY", "PILOT_ONLY",
        }
        and completeness == "COMPLETE"
        and sale_evidence_changed
        and rent_evidence_present
        and any(row.get("project_rank_eligible") for row in all_rows)
    )
    # A repeated full refresh that reuses the same collected sale evidence
    # must not manufacture a new historical observation.
    if mode_upper in {"PARTIAL_REFRESH", "RENT_ONLY", "REFERENCE_ONLY",
                      "RESCORE_ONLY", "PILOT", "RESCORE"}:
        qualifying_history_observation = False
    history_mod.save_run(
        history_db, run_id=run_id, snapshot_date=snapshot_date,
        rows=all_rows, project_rows=projects, mode=mode,
        started_at=started_at, completed=True,
        notes="v3.1 evidence-qualified calculation" + (
            f"; accepted_ai_price_corrections={corrections_applied}"
            if corrections_applied else ""
        ),
        segment_rows=segment_rows,
        source_snapshot_id=run_id,
        observation_period=current_month,
        sale_source_watermark=sale_watermark,
        rent_source_watermark=rent_watermark,
        evidence_coverage=evidence_coverage,
        data_quality_version=str(
            config.get("history", {}).get("data_quality_version", "3.1")
        ),
        financial_model_version=str(
            config.get("history", {}).get("financial_model_version", "3.1")
        ),
        configuration_hash=configuration_hash,
        qualifying_history_observation=qualifying_history_observation,
        run_kind="market_observation" if qualifying_history_observation else "calculation_run",
        collection_generation=collection_generation or run_id,
        collection_scope=collection_scope,
        observation_ids_hash=identity_hashes["observation_ids_hash"],
        sale_observation_ids_hash=identity_hashes["sale_observation_ids_hash"],
        rent_observation_ids_hash=identity_hashes["rent_observation_ids_hash"],
        source_data_hash=identity_hashes["source_data_hash"],
        evidence_completeness=completeness,
        is_new_observation=bool(qualifying_history_observation and sale_evidence_changed),
    )
    log.info("v3.1: observation run saved")
    project_history_rows = project_ranking.flatten_project_rows(
        history_mod.project_history(history_db, qualifying_only=True),
    )

    include_all = bool(
        config.get("verification", {}).get("audit", {}).get(
            "include_all_listings", True
        )
    )
    audit_rows = all_rows if include_all else [
        row for row in all_rows
        if row.get("investment_data_eligible")
        or row.get("material_review_required")
        or row.get("_hard_flags")
    ]
    full_audit = _audit_rows(all_rows)
    if include_all:
        audit = full_audit
    else:
        allowed_ids = {str(row.get("listing_id")) for row in audit_rows}
        audit = [
            row for row in full_audit
            if str(row.get("listing_id")) in allowed_ids
        ]
    rows_by_id = {str(row.get("listing_id")): row for row in all_rows}
    suspicious = _suspicious_rows(full_audit, rows_by_id)
    data_integrity_rows = [evidence_mod.audit_fields(row) for row in all_rows]
    rejected = _rejected_sale_rows(state_db)
    for item in rejected:
        data_integrity_rows.append({
            "listing_id": item.get("listing_id"),
            "listing_url": item.get("listing_url"),
            "unscored_reason": item.get("rejection_reason"),
            "source_payload_hash": item.get("source_payload_hash"),
            "source_observed_at": item.get("scraped_at"),
            "raw_payload_json": item.get("raw_payload_json"),
        })
    reference_rows = _reference_rows(all_rows)
    rental_match_rows = _rental_audit_rows(all_rows)
    opportunity_rows = _opportunity_rows(all_rows)
    for row in all_rows:
        row.pop("_is_scored", None)
        row.pop("_duplicate_group_size", None)

    return {
        "scored": scored,
        "unscored": unscored,
        "shortlist": shortlist,
        "project_rows": projects,
        "segment_rows": segment_rows,
        "project_history_rows": project_history_rows,
        "verification_audit_rows": audit,
        "suspicious_rows": suspicious,
        "data_integrity_rows": data_integrity_rows,
        "market_reference_rows": reference_rows,
        "rental_match_audit_rows": rental_match_rows,
        "opportunity_watchlist_rows": opportunity_rows,
        "detail_counts": detail_counts,
        "detail_request_stats": detail_request_stats,
        "accepted_price_corrections": corrections_applied,
        "run_id": run_id,
        "snapshot_date": snapshot_date,
        "evidence_coverage": evidence_coverage,
        "qualifying_history_observation": qualifying_history_observation,
        "configuration_hash": configuration_hash,
        "default_shortlist_eligible": len(eligible),
        "project_ranked": sum(1 for p in projects if p.get("Rank")),
        "project_provisional": sum(
            1 for p in projects if p.get("Ranking Confidence") == "PROVISIONAL"
        ),
        "segment_ranked": sum(1 for s in segment_rows if s.get("Segment Rank")),
    }


__all__ = ["process_v3", "SUSPICIOUS_FIELDS"]
