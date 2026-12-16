#!/usr/bin/env python3
"""v3 orchestration: credibility, selective verification, snapshots, ranking."""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Mapping

import analysis_columns as analysis
import credibility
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
    loan_cfg = config.get("loan", {})
    costs_cfg = config.get("costs", {})
    acquisition_cfg = config.get("acquisition", {})
    monthly_rent = float(row["monthly_rent"])
    area_sqft = float(row.get("area_sqft") or 0)
    if area_sqft <= 0:
        return False
    maintenance_psf = float(row.get("maintenance_psf") or _maintenance_psf(row, config))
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
    )
    row["price_original"] = row.get("price")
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
    }
    for target, source in mapping.items():
        row[target] = cash.get(source)
    row["price_corrected_by_ai"] = "yes"
    row["requires_manual_verification"] = "yes"
    notes = str(row.get("data_notes") or "")
    row["data_notes"] = (
        f"{notes}; AI-provided supported price RM{float(new_price):,.0f} "
        "(original price retained)"
    ).strip("; ")
    analysis.add_analysis_columns(row, config)
    return True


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


def process_v3(
    scored: list[dict[str, Any]], unscored: list[dict[str, Any]],
    config: Mapping[str, Any], *, state_db: str, rent_db: str,
    history_db: str, scraper: Any = None,
    verify_shortlist: bool = False, rescore_only: bool = False,
    run_id: str | None = None, snapshot_date: str | None = None,
    started_at: str | None = None, mode: str = "full",
) -> dict[str, Any]:
    """Run the deterministic-first v3 layer and persist a monthly snapshot."""
    all_rows = scored + unscored
    snapshot_date = snapshot_date or history_mod.snapshot_date_today()
    run_id = run_id or history_mod.new_run_id()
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

    # Preliminary deterministic credibility for every current ad.
    credibility.evaluate_listings(all_rows, config)
    ranking_v3.apply_v3_scores(scored, config)

    details: dict[str, dict[str, Any]] = {}
    do_details = bool(verify_shortlist) or bool(
        config.get("verification", {}).get("detail", {}).get("enabled", True)
        and not rescore_only
    )
    detail_counts = {"checked": 0, "active": 0, "inactive": 0, "fetch_failed": 0}
    if do_details and scraper is not None:
        candidates = verification.select_detail_candidates(all_rows, config)
        log.info("Stage 2: inspecting %s promising/suspicious detail pages", len(candidates))
        details = verification.fetch_details(
            all_rows, candidates, scraper, config, history_db,
        )
        detail_counts["checked"] = len(details)
        for detail in details.values():
            status = str(detail.get("status") or "fetch_failed")
            detail_counts[status] = detail_counts.get(status, 0) + 1
        verification.apply_detail_results(all_rows, details)
        # Detail text can reveal auction/room/mismatch evidence, so recompute
        # all deterministic risk fields after the new evidence arrives.
        credibility.evaluate_listings(all_rows, config, details_by_id=details)
        ranking_v3.apply_v3_scores(scored, config)
        log.info("Stage 2 detail summary: %s", detail_counts)

        # Stage 3: DeepSeek only for ambiguous, financially attractive candidates.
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
                corrected = result.get("corrected_price_if_supported")
                ai_cfg = config.get("verification", {}).get("ai", {})
                if (
                    corrected
                    and str(result.get("classification") or "").upper() == "REAL"
                    and float(result.get("confidence") or 0) >= float(
                        ai_cfg.get("corrected_price_min_confidence", 0.85)
                    )
                    and result.get("source_urls")
                ):
                    apply_reliable_ai_price(row, config, new_price=float(corrected))
            ranking_v3.apply_v3_scores(scored, config)
        else:
            log.info("Stage 3 skipped: DeepSeek API key not configured.")
    elif verify_shortlist:
        log.warning("Stage 2 skipped: no HTTP scraper available (rescore-only without network?)")

    # Final scores (after details/AI) and default wealth-building shortlist.
    ranking_v3.apply_v3_scores(scored, config)
    for row in unscored:
        row["default_shortlist_eligible"] = "no"

    shortlist_size = int(config.get("shortlist", {}).get("size", 20))
    eligible = [
        row for row in scored
        if row.get("default_shortlist_eligible") == "yes"
    ]
    eligible.sort(key=ranking_v3.ranking_key, reverse=True)
    shortlist = eligible[:shortlist_size]

    # Project history needs current+prior independent monthly snapshots.
    current_month = snapshot_date[:7]
    rent_counts = _rent_counts(rent_db)
    projects = project_ranking.build_current_project_metrics(
        all_rows, config, rent_counts, snapshot_date,
    )
    prior = [
        row for row in history_mod.project_history(history_db)
        if str(row.get("snapshot_month")) < current_month
    ]
    projects = project_ranking.apply_history_to_projects(
        projects, prior, config, current_month,
    )
    projects = project_ranking.rank_project_rows(projects)

    # Persist an append-only snapshot; historical aggregation selects one
    # completed run per calendar month.
    history_mod.save_run(
        history_db, run_id=run_id, snapshot_date=snapshot_date,
        rows=all_rows, project_rows=projects, mode=mode,
        started_at=started_at, completed=True,
        notes="v3 credibility+verification run",
    )
    project_history_rows = project_ranking.flatten_project_rows(
        history_mod.project_history(history_db),
    )

    # Rebuild the copy-ready prompt with the new risk/adjusted fields.
    for row in all_rows:
        if row.get("_is_scored"):
            analysis.add_analysis_columns(row, config)
        else:
            analysis.add_analysis_columns(
                row, config,
                missing_reason=row.get("unscored_reason", "insufficient data"),
            )

    audit = _audit_rows(all_rows)
    rows_by_id = {str(row.get("listing_id")): row for row in all_rows}
    suspicious = _suspicious_rows(audit, rows_by_id)
    for row in all_rows:
        row.pop("_is_scored", None)
        row.pop("_duplicate_group_size", None)

    return {
        "scored": scored,
        "unscored": unscored,
        "shortlist": shortlist,
        "project_rows": projects,
        "project_history_rows": project_history_rows,
        "verification_audit_rows": audit,
        "suspicious_rows": suspicious,
        "detail_counts": detail_counts,
        "run_id": run_id,
        "snapshot_date": snapshot_date,
        "default_shortlist_eligible": len(eligible),
        "project_ranked": sum(1 for p in projects if p.get("Rank")),
        "project_provisional": sum(
            1 for p in projects if p.get("Ranking Confidence") == "PROVISIONAL"
        ),
    }


__all__ = ["process_v3", "SUSPICIOUS_FIELDS"]
