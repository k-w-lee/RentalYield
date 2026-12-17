#!/usr/bin/env python3
"""Executable targeted segment collection for v3.1.3.

This module is deliberately separate from the full-market acquisition and
reference phases.  It consumes the canonical project/segment plan, reuses the
valid fresh sale observations already in the state database and performs only
the bounded collection needed for those exact segments:

* whole-unit monthly rental search for the target project;
* a separate unrestricted asking-price reference search in the target's own
  geographical area (no rm100k-1m acquisition budget filter);
* mandatory detail-page verification for independent sale units in the target
  segment, but only after rent/reference collection and only when the segment
  still has a realistic path to qualification.

Every HTTP call is made through the same run-scoped BudgetedScraper and shared
PortalAccessBreaker used by the full pipeline.  Retries and additional pages
count against the hard budget.  No global district discovery, no full market
acquisition scrape and no paid-AI call is performed.
"""

from __future__ import annotations

import csv
import json
import logging
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any, Mapping

import identity
import pg_common as pgb
import portal_access
import rent_proxy as rp
import segments
import verification

log = logging.getLogger(__name__)

PLAN_REQUIRED_COLUMNS = {
    "Plan Rank", "Canonical Project ID", "Project Name", "Segment Key",
    "Planned Detail Requests", "Planned Reference Requests",
    "Planned Rental Requests", "Planned Total Requests",
}

VALID_RENT_AREA_UNITS = {"sqft", "sqm_converted", "converted_sqm"}

TARGETED_EXECUTION_COLUMNS = [
    "Plan Rank", "Canonical Project ID", "Project Name", "Segment Key",
    "Status", "Status Reason",
    "Rental Requests", "Rental Responses", "Rental Successful Responses",
    "Rental Stored Observations", "Rental Usable Observations",
    "Reference Requests", "Reference Responses",
    "Reference Successful Responses", "Reference Stored Observations",
    "Reference Usable Observations",
    "Detail Requests", "Detail Responses", "Detail Stored Payloads",
    "Detail Matched Units After",
    "Total Requests", "Total Responses Received",
    "Remaining Rental Gap", "Remaining Reference Gap",
    "Remaining Detail Gap",
    "Unrestricted Reference Count", "Supported Reference Count",
    "Compatible Rental Count", "Matched Detail Count",
    "Notes",
]


def _int(value: Any) -> int:
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return 0


def _now() -> str:
    from scraper import utc_now_iso
    return utc_now_iso()


def _budget_counters(budget: Any) -> tuple[int, int]:
    if budget is None:
        return 0, 0
    return int(getattr(budget, "requests", 0)), int(getattr(budget, "successes", 0))


def _phase_template() -> dict[str, Any]:
    return {
        "requests": 0,
        "responses": 0,
        "successful_responses": 0,
        "stored_observations": 0,
        "usable_observations": 0,
        "status": "NOT_ATTEMPTED",
        "note": "",
    }


def load_targeted_plan(
    plan_path: str | Path, *, limit: int | None = None,
) -> list[dict[str, Any]]:
    """Read and validate the canonical targeted collection plan CSV."""
    path = Path(plan_path)
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = PLAN_REQUIRED_COLUMNS - set(reader.fieldnames or [])
        if missing:
            raise ValueError(
                "targeted collection plan is missing columns: "
                + ", ".join(sorted(missing))
            )
        rows: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for raw in reader:
            canonical = str(raw.get("Canonical Project ID") or "").strip()
            segment_key = str(raw.get("Segment Key") or "").strip()
            if not canonical or not segment_key:
                raise ValueError("targeted plan row has blank canonical ID or segment key")
            key = (canonical, segment_key)
            if key in seen:
                continue
            seen.add(key)
            row = dict(raw)
            row["Plan Rank"] = _int(raw.get("Plan Rank"))
            row["Canonical Project ID"] = canonical
            row["Segment Key"] = segment_key
            for column in (
                "Planned Detail Requests", "Planned Reference Requests",
                "Planned Rental Requests", "Planned Total Requests",
            ):
                row[column] = _int(raw.get(column))
            rows.append(row)
    rows.sort(key=lambda row: (
        int(row.get("Plan Rank") or 0), str(row.get("Canonical Project ID")),
        str(row.get("Segment Key")),
    ))
    if limit is not None:
        rows = rows[: max(0, int(limit))]
    return rows


def _unit_key(row: Mapping[str, Any]) -> str:
    return str(row.get("canonical_unit_id") or row.get("listing_id") or "")


def _prepare_target_rows(seg_rows: list[dict[str, Any]], config: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Copy rows and add the derived identity fields used by the pipeline."""
    from scraper import _backfill_provenance
    prepared: list[dict[str, Any]] = []
    for original in seg_rows:
        row = dict(original)
        _backfill_provenance(row, config)
        row.setdefault("sale_scraped_at", row.get("scraped_at") or "")
        row["geographic_state"] = identity.geographic_state(row)
        token = identity.extract_unit_token(
            row.get("listing_title"), row.get("listing_meta_json"),
            row.get("address"),
        )
        row["unit_token"] = token or row.get("unit_token") or ""
        row["canonical_unit_id"] = identity.canonical_unit_id(
            str(row.get("canonical_project_id") or ""),
            row.get("bedrooms"), row.get("bathrooms"), row.get("area_sqft"),
            row.get("price"), listing_id=row.get("listing_id"),
            unit_token=row.get("unit_token") or None,
        )
        prepared.append(row)
    return prepared


def _rental_usable(item: Mapping[str, Any]) -> bool:
    """Same evidence semantics as the rent cache's usable-observation gate."""
    term = str(item.get("rental_term_status") or "").strip().lower()
    if term in {"", "unknown", "short_term", "short-term"}:
        return False
    return (
        str(item.get("whole_unit_status") or "").lower() == "whole"
        and str(item.get("rental_frequency") or "").lower() == "monthly"
        and str(item.get("area_unit_status") or "").lower() in VALID_RENT_AREA_UNITS
    )


def _segment_rental_summary(
    seg_rows: list[dict[str, Any]], rent_db: str,
    canonical_project_id: str, project_name: str,
    config: Mapping[str, Any],
) -> dict[str, Any]:
    """Compatible rental evidence for this one target segment only."""
    if not seg_rows:
        return {"shortage": True, "independent_rent_count": 0,
                "compatible_rent_count": 0, "reason": "no_sale_rows"}
    areas = sorted(
        float(row["area_sqft"]) for row in seg_rows
        if row.get("area_sqft") not in (None, "") and float(row["area_sqft"]) > 0
    )
    if not areas:
        return {"shortage": True, "independent_rent_count": 0,
                "compatible_rent_count": 0, "reason": "no_area"}
    median_area = areas[len(areas) // 2]
    representative = sorted(
        seg_rows,
        key=lambda row: abs(float(row.get("area_sqft") or 0) - median_area),
    )[0]
    try:
        lookup = rp.RentLookup(rent_db, config=config)
        result = lookup.lookup_compatible(
            project_name, representative.get("bedrooms"), median_area,
            canonical_project_id=canonical_project_id,
            property_type=representative.get("property_type"),
            layout_type=representative.get("layout_type"),
            config=config,
        )
    except Exception as exc:  # diagnostics only; leave collection safe
        return {"shortage": True, "independent_rent_count": 0,
                "compatible_rent_count": 0, "reason": f"lookup_failed:{exc}"}
    independent = int(result.get("independent_rent_count") or 0)
    compatible = int(result.get("compatible_rent_count") or 0)
    min_high = int(
        config.get("rent_matching", {}).get("min_high_confidence_comps", 5)
    )
    return {
        "shortage": independent < min_high,
        "independent_rent_count": independent,
        "compatible_rent_count": compatible,
        "min_high_confidence_comps": min_high,
        "rent_confidence": result.get("rent_confidence"),
    }


def _detail_state(
    prepared_rows: list[dict[str, Any]], history_db: str,
    config: Mapping[str, Any],
) -> dict[str, Any]:
    """Restore cached detail evidence on copies and summarise matched units."""
    working = [dict(row) for row in prepared_rows]
    verification.restore_cached_details(working, history_db, config)
    matched = {
        _unit_key(row) for row in working if row.get("detail_fields_matched")
    }
    fresh = {
        _unit_key(row) for row in working
        if row.get("detail_fields_matched")
        and str(row.get("verification_freshness_status") or "").upper() == "ACTIVE"
    }
    return {
        "rows": working,
        "matched_units": matched,
        "fresh_matched_units": fresh,
    }


def _select_detail_ids(
    prepared_rows: list[dict[str, Any]], state: Mapping[str, Any],
    max_count: int,
) -> list[Any]:
    """Pick at most one listing per independent unit still lacking detail."""
    by_unit: dict[str, dict[str, Any]] = {}
    matched = set(state.get("matched_units") or ())
    ordered = sorted(prepared_rows, key=lambda row: (
        0 if str(row.get("price_semantic_status") or "").upper() == "SUPPORTED" else 1,
        0 if str(row.get("area_unit_status") or "").lower() in VALID_RENT_AREA_UNITS else 1,
        -int(bool(row.get("data_integrity_valid"))),
        str(row.get("scraped_at") or row.get("source_observed_at") or ""),
        str(row.get("listing_id") or ""),
    ), reverse=False)
    for row in ordered:
        unit = _unit_key(row)
        if not unit or unit in matched or unit in by_unit:
            continue
        if not (row.get("listing_url") or row.get("url")):
            continue
        by_unit[unit] = row
    return [row.get("listing_id") for row in list(by_unit.values())[: max(0, int(max_count))]]


def _note(record: dict[str, Any], text: str) -> None:
    if text and text not in record["notes"]:
        record["notes"].append(text)


def _record_phase_requests(
    phase: dict[str, Any], before: tuple[int, int], budget: Any,
) -> None:
    after = _budget_counters(budget)
    phase["requests"] = max(0, after[0] - before[0])
    phase["responses"] = max(0, after[1] - before[1])


def _add_phase_requests(
    phase: dict[str, Any], before: tuple[int, int], budget: Any,
) -> None:
    after = _budget_counters(budget)
    phase["requests"] = int(phase.get("requests") or 0) + max(
        0, after[0] - before[0],
    )
    phase["responses"] = int(phase.get("responses") or 0) + max(
        0, after[1] - before[1],
    )


def _blocked(breaker: Any, before_total: int | None) -> bool:
    if breaker is None:
        return False
    try:
        return int(getattr(breaker, "total_blocked", 0)) > int(before_total or 0)
    except (TypeError, ValueError):
        return False


def _execute_rental_phase(
    record: dict[str, Any], *, target: Mapping[str, Any], seg_rows: list[dict[str, Any]],
    config: Mapping[str, Any], scraper: Any, budget: Any, rent_db: str,
    state_db: str, project_name: str, canonical: str,
) -> tuple[bool, bool]:
    """Run one bounded rental search.  Returns (access_restricted, budget_exhausted)."""
    phase = record["phases"]["rental"]
    phase["status"] = "NOT_NEEDED"
    planned = int(target.get("Planned Rental Requests") or 0)
    if planned <= 0:
        phase["note"] = "plan allocated no rental requests"
        return False, False
    rental = _segment_rental_summary(
        seg_rows, rent_db, canonical, project_name, config,
    )
    record["rental_evidence_before"] = rental
    if not rental.get("shortage"):
        phase["note"] = "compatible rental evidence already sufficient"
        return False, False
    if canonical in record.setdefault("_rental_searched_this_run", set()):
        phase["note"] = "rental search already attempted for this canonical project in this run"
        phase["status"] = "REUSED_IN_RUN"
        return False, False
    if budget is not None and getattr(budget, "exhausted", False):
        phase["status"] = "BUDGET_EXHAUSTED"
        return False, True
    import scraper as scraper_mod
    before = _budget_counters(budget)
    breaker = getattr(scraper, "access_breaker", None)
    blocked_before = int(getattr(breaker, "total_blocked", 0)) if breaker is not None else 0
    max_pages = min(planned, max(1, int(getattr(budget, "remaining", planned) or planned)))
    delay = float(config.get("scraper", {}).get("rent_request_delay_seconds", 0.5))
    try:
        listings, meta = rp.scrape_rent_by_project(
            project_name, scraper, delay=delay, max_pages=max_pages,
            config=config, canonical_project_id=canonical,
            state=str(record.get("_geographic_state") or "") or None,
        )
    except portal_access.PortalAccessRestricted as exc:
        _record_phase_requests(phase, before, budget)
        phase["status"] = "ACCESS_RESTRICTED"
        phase["note"] = str(exc)[:300]
        _note(record, "rental search blocked by shared portal circuit breaker")
        return True, False
    except Exception as exc:
        _record_phase_requests(phase, before, budget)
        if isinstance(exc, getattr(scraper_mod, "RequestBudgetExceeded", ())):
            phase["status"] = "BUDGET_EXHAUSTED"
            return False, True
        if _blocked(breaker, blocked_before):
            phase["status"] = "ACCESS_RESTRICTED"
            _note(record, "rental search received a blocking portal response")
            return True, False
        phase["status"] = "FAILED"
        phase["note"] = str(exc)[:300]
        _note(record, f"rental search failed: {str(exc)[:180]}")
        return False, bool(budget is not None and getattr(budget, "exhausted", False))
    _record_phase_requests(phase, before, budget)
    if _blocked(breaker, blocked_before):
        # We do not persist an apparently valid result fetched after a denial
        # signal; stop all further portal collection immediately.
        phase["status"] = "ACCESS_RESTRICTED"
        _note(record, "rental search received a blocking portal response")
        return True, False
    record["_rental_searched_this_run"].add(canonical)
    phase["successful_responses"] = int(meta.get("page_count") or 0)
    phase["stored_observations"] = len(listings)
    phase["usable_observations"] = sum(1 for item in listings if _rental_usable(item))
    phase["status"] = "COLLECTED" if listings else "ZERO_RESULT"
    # Preserve any existing usable cache if an empty search is returned.
    existing_usable = 0
    try:
        existing_usable = int(rp.project_rent_evidence_summary(
            rent_db, canonical, config=config,
        ).get("usable_observations") or 0)
    except Exception:
        existing_usable = 0
    if listings or existing_usable == 0:
        rp.replace_project_rents(
            rent_db, project_name, listings, searched_at=_now(),
            meta=meta, canonical_project_id=canonical,
            state=str(record.get("_geographic_state") or "") or None,
            config=config,
        )
    else:
        phase["note"] = "empty search did not erase existing usable rental cache"
    if str(meta.get("coverage_status") or "").upper() == "CAPPED":
        phase["page_capped"] = True
    return False, bool(budget is not None and getattr(budget, "exhausted", False))


def _execute_reference_phase(
    record: dict[str, Any], *, target: Mapping[str, Any], config: Mapping[str, Any],
    scraper: Any, budget: Any, state_db: str, area_name: str,
    state_for_parse: str, district_code: str,
) -> tuple[bool, bool]:
    """Bounded unrestricted asking-price search in the target's own area."""
    phase = record["phases"]["reference"]
    phase["status"] = "NOT_NEEDED"
    planned = int(target.get("Planned Reference Requests") or 0)
    if planned <= 0:
        phase["note"] = "plan allocated no reference requests"
        return False, False
    if not area_name:
        phase["status"] = "FAILED"
        phase["note"] = "target sale rows have no area for a scoped reference search"
        _note(record, "reference search skipped: no target area available")
        return False, False
    scope_key = (str(state_for_parse or ""), str(area_name), str(district_code or ""))
    if scope_key in record.setdefault("_reference_scopes_this_run", set()):
        phase["note"] = "reference search already performed for this area in this run"
        phase["status"] = "REUSED_IN_RUN"
        return False, False
    import scraper as scraper_mod
    delay = float(config.get("scraper", {}).get("request_delay_seconds", 2))
    breaker = getattr(scraper, "access_breaker", None)
    blocked_before = int(getattr(breaker, "total_blocked", 0)) if breaker is not None else 0
    pending: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    pages_ok = 0
    page = 1
    total_pages = 0
    budget_exhausted = False
    access_restricted = False
    while page <= planned:
        if budget is not None and getattr(budget, "exhausted", False):
            budget_exhausted = True
            break
        before = _budget_counters(budget)
        url = scraper_mod.build_sale_url(
            district_code or None, area_name, page, config, "market_reference",
        )
        try:
            result = scraper_mod.scrape_sale_page(
                url, scraper, delay, max_retries=1,
            )
        except portal_access.PortalAccessRestricted as exc:
            _add_phase_requests(phase, before, budget)
            phase["status"] = "ACCESS_RESTRICTED"
            phase["note"] = str(exc)[:300]
            _note(record, "reference search blocked by shared portal circuit breaker")
            return True, False
        # scrape_sale_page has already returned; account its request delta.
        _add_phase_requests(phase, before, budget)
        if _blocked(breaker, blocked_before):
            phase["status"] = "ACCESS_RESTRICTED"
            _note(record, "reference search received a blocking portal response")
            return True, False
        if result is None:
            if budget is not None and getattr(budget, "exhausted", False):
                budget_exhausted = True
            elif pages_ok:
                phase["status"] = "PARTIAL"
                phase["note"] = f"reference page {page} request failed after {pages_ok} page(s)"
                _note(record, f"reference search page {page} failed")
            else:
                phase["status"] = "FAILED"
                phase["note"] = f"reference page {page} request failed"
                _note(record, f"reference search page {page} failed")
            break
        listings_raw, new_total, _current, _result_count = result
        pages_ok += 1
        phase["successful_responses"] = int(phase["successful_responses"]) + 1
        total_pages = new_total if new_total > 0 else total_pages
        observed_at = scraper_mod.utc_now_iso()
        for entry in listings_raw:
            item, reason, raw_meta = scraper_mod.parse_sale_listing_detailed(
                entry, area_name, state_for_parse, district_code or None,
                config, mode="market_reference", observed_at=observed_at,
            )
            if item:
                pending.append(item)
            else:
                rejected.append({
                    "listing_id": raw_meta.get("listing_id"),
                    "listing_url": raw_meta.get("listing_url", ""),
                    "state": state_for_parse,
                    "area_name": area_name,
                    "rejection_reason": reason,
                    "scraped_at": observed_at,
                    "source_payload_hash": raw_meta.get("source_payload_hash", ""),
                    "raw_payload_json": raw_meta.get("raw_payload_json", ""),
                })
        if rejected:
            scraper_mod.record_rejected_sale_entries(state_db, rejected)
            rejected = []
        if pending:
            # Raw card metadata, source hash and source_observed_at are kept
            # exactly as parsed by the production reference parser.
            scraper_mod.upsert_reference_listings(state_db, pending, scraped_at=_now())
            phase["stored_observations"] = int(phase["stored_observations"]) + len(pending)
            phase["usable_observations"] = int(phase["usable_observations"]) + sum(
                1 for item in pending
                if str(item.get("price_semantic_status") or "").upper() == "SUPPORTED"
            )
            pending = []
        if total_pages and page >= total_pages:
            break
        if not listings_raw:
            break
        if page >= planned and total_pages and page < total_pages:
            phase["page_capped"] = True
        page += 1
    if pages_ok:
        record.setdefault("_reference_scopes_this_run", set()).add(scope_key)
        if phase["status"] not in {
            "FAILED", "ACCESS_RESTRICTED", "PARTIAL",
        }:
            phase["status"] = "CAPPED" if phase.get("page_capped") else "COLLECTED"
    else:
        if phase["status"] not in {"FAILED", "ACCESS_RESTRICTED", "BUDGET_EXHAUSTED"}:
            phase["status"] = "FAILED" if not budget_exhausted else "BUDGET_EXHAUSTED"
    if budget_exhausted and phase["status"] not in {
        "ACCESS_RESTRICTED", "FAILED",
    }:
        phase["status"] = "BUDGET_EXHAUSTED"
    return access_restricted, budget_exhausted


def _execute_detail_phase(
    record: dict[str, Any], *, target: Mapping[str, Any],
    prepared_rows: list[dict[str, Any]], config: Mapping[str, Any],
    scraper: Any, budget: Any, history_db: str, rent_db: str,
    canonical: str, project_name: str, seg_rows: list[dict[str, Any]],
) -> tuple[bool, bool]:
    """Fetch mandatory detail evidence only for an evidence-viable segment."""
    phase = record["phases"]["detail"]
    phase["status"] = "NOT_NEEDED"
    planned = int(target.get("Planned Detail Requests") or 0)
    if planned <= 0:
        phase["note"] = "plan allocated no detail requests"
        return False, False
    state = _detail_state(prepared_rows, history_db, config)
    record["detail_matched_units_before"] = len(state["matched_units"])
    missing_units = len({
        _unit_key(row) for row in prepared_rows
    } - set(state["matched_units"]))
    if missing_units <= 0:
        phase["note"] = "every independent target unit already has matched detail evidence"
        record["detail_matched_units_after"] = len(state["matched_units"])
        return False, False
    rental = _segment_rental_summary(
        seg_rows, rent_db, canonical, project_name, config,
    )
    record["rental_evidence_after_collection"] = rental
    if rental.get("shortage"):
        phase["status"] = "SKIPPED"
        phase["note"] = (
            "skipped detail requests: target segment still lacks sufficient "
            "compatible whole-unit monthly rental evidence"
        )
        _note(record, "detail requests skipped because rental evidence is still insufficient")
        record["detail_matched_units_after"] = len(state["matched_units"])
        return False, False
    if budget is not None and getattr(budget, "exhausted", False):
        phase["status"] = "BUDGET_EXHAUSTED"
        record["detail_matched_units_after"] = len(state["matched_units"])
        return False, True
    ids = _select_detail_ids(
        prepared_rows, state,
        min(planned, int(getattr(budget, "remaining", planned) or planned)),
    )
    if not ids:
        phase["status"] = "SKIPPED"
        phase["note"] = "no independent unit without detail had a listing URL"
        record["detail_matched_units_after"] = len(state["matched_units"])
        return False, False
    before = _budget_counters(budget)
    breaker = getattr(scraper, "access_breaker", None)
    blocked_before = int(getattr(breaker, "total_blocked", 0)) if breaker is not None else 0
    stats: dict[str, Any] = {}
    try:
        verification.fetch_details(
            prepared_rows, ids, scraper, config, history_db,
            stats=stats, max_requests=len(ids),
        )
    except portal_access.PortalAccessRestricted as exc:
        _record_phase_requests(phase, before, budget)
        phase["status"] = "ACCESS_RESTRICTED"
        phase["note"] = str(exc)[:300]
        _note(record, "detail verification blocked by shared portal circuit breaker")
        state_after = _detail_state(prepared_rows, history_db, config)
        record["detail_matched_units_after"] = len(state_after["matched_units"])
        return True, False
    except Exception as exc:
        _record_phase_requests(phase, before, budget)
        phase["status"] = "FAILED"
        phase["note"] = str(exc)[:300]
        _note(record, f"detail verification failed: {str(exc)[:180]}")
        state_after = _detail_state(prepared_rows, history_db, config)
        record["detail_matched_units_after"] = len(state_after["matched_units"])
        return False, bool(budget is not None and getattr(budget, "exhausted", False))
    _record_phase_requests(phase, before, budget)
    if _blocked(breaker, blocked_before):
        phase["status"] = "ACCESS_RESTRICTED"
        _note(record, "detail verification received a blocking portal response")
        state_after = _detail_state(prepared_rows, history_db, config)
        record["detail_matched_units_after"] = len(state_after["matched_units"])
        return True, False
    phase["successful_responses"] = int(stats.get("unique_evidence_records") or 0)
    phase["stored_observations"] = int(stats.get("unique_evidence_records") or 0)
    phase["selected_ids"] = len(ids)
    phase["status"] = "COLLECTED" if phase["successful_responses"] else "ZERO_RESULT"
    state_after = _detail_state(prepared_rows, history_db, config)
    record["detail_matched_units_after"] = len(state_after["matched_units"])
    phase["usable_observations"] = max(
        0, len(state_after["matched_units"]) - len(state["matched_units"]),
    )
    record["_detail_state"] = {
        "matched_units": len(state_after["matched_units"]),
        "fresh_matched_units": len(state_after["fresh_matched_units"]),
    }
    return False, bool(budget is not None and getattr(budget, "exhausted", False))


def execute_targeted_plan(
    plan_path: str | Path, config: Mapping[str, Any], scraper: Any, *,
    state_db: str, rent_db: str, history_db: str,
    breaker: Any = None, plan_limit: int | None = None,
) -> dict[str, Any]:
    """Execute the canonical targeted collection plan against real parsers.

    The function stops immediately when the shared portal breaker is tripped
    or when a blocking response is observed, and never starts a new segment
    unless enough hard budget remains for its full planned allocation.
    """
    import scraper as scraper_mod
    plan = load_targeted_plan(plan_path, limit=plan_limit)
    budget = getattr(scraper, "budget", None)
    if breaker is None:
        breaker = getattr(scraper, "access_breaker", None)
    sale_rows = scraper_mod.identity_reconciled_sale_rows(state_db)
    by_canonical: dict[str, list[dict[str, Any]]] = {}
    for row in sale_rows:
        by_canonical.setdefault(str(row.get("canonical_project_id") or ""), []).append(row)

    summary: dict[str, Any] = {
        "generated_at": _now(),
        "plan_path": str(plan_path),
        "plan_rows": len(plan),
        "outcome": "PENDING",
        "access_restricted": False,
        "budget_exhausted": False,
        "request_budget": {
            "max_requests": int(getattr(budget, "max_requests", 0) or 0),
            "requests_before": _budget_counters(budget)[0],
            "requests_after": _budget_counters(budget)[0],
            "responses_after": _budget_counters(budget)[1],
        },
        "phase_totals": {
            name: _phase_template() for name in ("rental", "reference", "detail")
        },
        "targets": [],
        "portal_breaker": breaker.snapshot() if hasattr(breaker, "snapshot") else {},
    }
    rental_searched: set[str] = set()
    reference_scopes: set[tuple[str, str, str]] = set()
    stop_access = bool(getattr(breaker, "tripped", False))
    stop_budget = bool(budget is not None and getattr(budget, "exhausted", False))
    if stop_access:
        summary["access_restricted"] = True

    for target in plan:
        canonical = str(target.get("Canonical Project ID") or "")
        segment_key = str(target.get("Segment Key") or "")
        record: dict[str, Any] = {
            "plan_rank": int(target.get("Plan Rank") or 0),
            "canonical_project_id": canonical,
            "segment_key": segment_key,
            "project_name": str(target.get("Project Name") or ""),
            "location": str(target.get("Location") or ""),
            "status": "PENDING",
            "status_reason": "",
            "phases": {name: _phase_template() for name in ("rental", "reference", "detail")},
            "notes": [],
            "requests_total": 0,
            "responses_total": 0,
            "remaining_gaps": {"rental": None, "reference": None, "detail": None},
            "detail_matched_units_before": 0,
            "detail_matched_units_after": 0,
            "_rental_searched_this_run": rental_searched,
            "_reference_scopes_this_run": reference_scopes,
        }
        summary["targets"].append(record)
        if stop_access:
            record["status"] = "ACCESS_RESTRICTED"
            record["status_reason"] = "shared portal circuit breaker is tripped"
            continue
        if stop_budget:
            record["status"] = "BUDGET_EXHAUSTED"
            record["status_reason"] = "request budget exhausted before this target started"
            continue
        if budget is not None and getattr(budget, "remaining", 0) < int(
            target.get("Planned Total Requests") or 0
        ):
            stop_budget = True
            record["status"] = "BUDGET_EXHAUSTED"
            record["status_reason"] = (
                "not enough hard budget remains for the full planned allocation"
            )
            continue
        all_rows = by_canonical.get(canonical, [])
        seg_rows = []
        for row in all_rows:
            try:
                if segments.segment_key(row, config) == segment_key:
                    seg_rows.append(row)
            except Exception:
                continue
        if not seg_rows:
            record["status"] = "FAILED"
            record["status_reason"] = "canonical project/segment not found after identity reconciliation"
            _note(record, "no network requests were made for an unmatched plan target")
            continue
        name_counts = Counter(
            str(row.get("project_name") or "") for row in seg_rows
        )
        project_name = sorted(
            name_counts.items(), key=lambda item: (-item[1], item[0]),
        )[0][0]
        geo_counts = Counter(
            str(row.get("geographic_state") or row.get("state") or "") for row in seg_rows
        )
        geographic_state = sorted(
            geo_counts.items(), key=lambda item: (-item[1], item[0]),
        )[0][0]
        search_state_counts = Counter(
            str(row.get("state") or "") for row in seg_rows
        )
        search_state = sorted(
            search_state_counts.items(), key=lambda item: (-item[1], item[0]),
        )[0][0]
        area_counts = Counter(
            str(row.get("area_name") or "") for row in seg_rows
        )
        area_name = sorted(
            area_counts.items(), key=lambda item: (-item[1], item[0]),
        )[0][0] if area_counts else ""
        code_counts = Counter(
            str(row.get("district_code") or "") for row in seg_rows
            if str(row.get("district_code") or "")
        )
        district_code = (
            sorted(code_counts.items(), key=lambda item: (-item[1], item[0]))[0][0]
            if code_counts else ""
        )
        prepared = _prepare_target_rows(seg_rows, config)
        record["_geographic_state"] = geographic_state
        record["_search_state"] = search_state
        record["_area_name"] = area_name
        record["_district_code"] = district_code
        record["_project_name_resolved"] = project_name
        log.info(
            "Targeted %s [%s] (%s): %s units — rental %s, reference %s, detail %s",
            project_name, canonical, segment_key, len(seg_rows),
            target.get("Planned Rental Requests"),
            target.get("Planned Reference Requests"),
            target.get("Planned Detail Requests"),
        )

        access, exhausted = _execute_rental_phase(
            record, target=target, seg_rows=seg_rows, config=config,
            scraper=scraper, budget=budget, rent_db=rent_db,
            state_db=state_db, project_name=project_name, canonical=canonical,
        )
        if access or exhausted:
            stop_access = stop_access or access
            stop_budget = stop_budget or exhausted
            summary["access_restricted"] = summary["access_restricted"] or access
            record["status"] = "ACCESS_RESTRICTED" if access else "BUDGET_EXHAUSTED"
            record["status_reason"] = record["phases"]["rental"].get("note") or record["status"]
            log.warning("Targeted collection stopped during rental phase: %s", record["status"])
            _finalize_record_requests(record)
            continue

        access, exhausted = _execute_reference_phase(
            record, target=target, config=config, scraper=scraper,
            budget=budget, state_db=state_db, area_name=area_name,
            state_for_parse=search_state or geographic_state,
            district_code=district_code,
        )
        if access or exhausted:
            stop_access = stop_access or access
            stop_budget = stop_budget or exhausted
            summary["access_restricted"] = summary["access_restricted"] or access
            record["status"] = "ACCESS_RESTRICTED" if access else "BUDGET_EXHAUSTED"
            record["status_reason"] = record["phases"]["reference"].get("note") or record["status"]
            log.warning("Targeted collection stopped during reference phase: %s", record["status"])
            _finalize_record_requests(record)
            continue

        access, exhausted = _execute_detail_phase(
            record, target=target, prepared_rows=prepared,
            config=config, scraper=scraper, budget=budget,
            history_db=history_db, rent_db=rent_db, canonical=canonical,
            project_name=project_name, seg_rows=seg_rows,
        )
        if access or exhausted:
            stop_access = stop_access or access
            stop_budget = stop_budget or exhausted
            summary["access_restricted"] = summary["access_restricted"] or access
            record["status"] = "ACCESS_RESTRICTED" if access else "BUDGET_EXHAUSTED"
            record["status_reason"] = record["phases"]["detail"].get("note") or record["status"]
            log.warning("Targeted collection stopped during detail phase: %s", record["status"])
            _finalize_record_requests(record)
            continue

        statuses = {
            name: str(record["phases"][name].get("status") or "")
            for name in ("rental", "reference", "detail")
        }
        if "PARTIAL" in statuses.values():
            record["status"] = "PARTIAL"
            record["status_reason"] = "one or more targeted request phases partially failed"
        elif "FAILED" in statuses.values():
            record["status"] = "FAILED" if all(
                value in {"FAILED", "NOT_NEEDED", "NOT_ATTEMPTED", "SKIPPED"}
                for value in statuses.values()
            ) else "PARTIAL"
            record["status_reason"] = "one or more targeted requests failed"
        elif "SKIPPED" in statuses.values():
            record["status"] = "PARTIAL"
            record["status_reason"] = "detail skipped after evidence-viability gate"
        elif "CAPPED" in statuses.values():
            record["status"] = "CAPPED"
            record["status_reason"] = "collection depth cap reached"
        else:
            record["status"] = "COMPLETE"
        _finalize_record_requests(record)
        log.info(
            "Targeted %s [%s]: %s (%s requests)", project_name, canonical,
            record["status"], record["requests_total"],
        )
        if budget is not None and getattr(budget, "exhausted", False):
            stop_budget = True

    summary["request_budget"]["requests_after"] = _budget_counters(budget)[0]
    summary["request_budget"]["responses_after"] = _budget_counters(budget)[1]
    summary["request_budget"]["requests_used"] = max(
        0, summary["request_budget"]["requests_after"]
        - summary["request_budget"]["requests_before"],
    )
    for name in ("rental", "reference", "detail"):
        total = _phase_template()
        for record in summary["targets"]:
            phase = record["phases"][name]
            for key in (
                "requests", "responses", "successful_responses",
                "stored_observations", "usable_observations",
            ):
                total[key] = int(total[key]) + int(phase.get(key) or 0)
        summary["phase_totals"][name] = total
    statuses = [str(record.get("status") or "") for record in summary["targets"]]
    summary["budget_exhausted"] = bool(stop_budget)
    summary["access_restricted"] = bool(
        summary["access_restricted"] or stop_access
    )
    summary["portal_breaker"] = (
        breaker.snapshot() if hasattr(breaker, "snapshot") else {}
    )
    if summary["access_restricted"]:
        summary["outcome"] = "ACCESS_RESTRICTED"
    elif summary["budget_exhausted"]:
        summary["outcome"] = "BUDGET_EXHAUSTED"
    elif any(status in {"FAILED", "PARTIAL", "CAPPED"} for status in statuses):
        summary["outcome"] = "PARTIAL"
    elif statuses and all(status == "COMPLETE" for status in statuses):
        summary["outcome"] = "COMPLETE"
    else:
        summary["outcome"] = "PARTIAL" if statuses else "FAILED"
    _strip_private(summary)
    return summary


def _finalize_record_requests(record: dict[str, Any]) -> None:
    record["requests_total"] = sum(
        int(record["phases"][name].get("requests") or 0)
        for name in ("rental", "reference", "detail")
    )
    record["responses_total"] = sum(
        int(record["phases"][name].get("responses") or 0)
        for name in ("rental", "reference", "detail")
    )


def _strip_private(summary: dict[str, Any]) -> None:
    for record in summary.get("targets", []):
        for key in list(record):
            if str(key).startswith("_"):
                record.pop(key, None)


def apply_queue_gaps(
    summary: dict[str, Any], queue_rows: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Annotate target records with remaining evidence gaps after rescoring."""
    by_key = {
        (str(row.get("Canonical Project ID") or ""), str(row.get("Segment Key") or "")): row
        for row in (queue_rows or [])
    }
    totals = {"rental": 0, "reference": 0, "detail": 0}
    for record in summary.get("targets", []):
        key = (
            str(record.get("canonical_project_id") or ""),
            str(record.get("segment_key") or ""),
        )
        row = by_key.get(key)
        if not row:
            record["remaining_gaps"] = {"rental": 0, "reference": 0, "detail": 0}
            record["in_research_queue"] = False
            record["queue_evidence"] = {}
            continue
        planning = row.get("_planning") or {}
        gaps = {
            "rental": int(planning.get("rental_gap") or 0),
            "reference": int(planning.get("reference_gap") or 0),
            "detail": int(planning.get("detail_gap") or 0),
        }
        record["remaining_gaps"] = gaps
        record["in_research_queue"] = True
        record["queue_evidence"] = {
            "supported_reference_count": int(row.get("Supported Reference Count") or 0),
            "unrestricted_reference_count": int(row.get("Unrestricted Reference Count") or 0),
            "compatible_rental_count": int(row.get("Compatible Rental Evidence Count") or 0),
            "matched_detail_count": int(row.get("Matched Detail Evidence Count") or 0),
        }
        for key_name in totals:
            totals[key_name] += gaps[key_name]
    summary["remaining_gap_totals"] = totals
    return summary


def write_targeted_collection_artifacts(
    output_dir: str | Path, summary: dict[str, Any],
) -> None:
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "targeted_collection_execution.json").write_text(
        json.dumps(summary, indent=2, sort_keys=False, default=str) + "\n",
        encoding="utf-8",
    )
    rows: list[dict[str, Any]] = []
    for record in summary.get("targets", []):
        phases = record.get("phases") or {}
        rental = phases.get("rental") or {}
        reference = phases.get("reference") or {}
        detail = phases.get("detail") or {}
        gaps = record.get("remaining_gaps") or {}
        evidence = record.get("queue_evidence") or {}
        rows.append({
            "Plan Rank": record.get("plan_rank"),
            "Canonical Project ID": record.get("canonical_project_id"),
            "Project Name": record.get("project_name"),
            "Segment Key": record.get("segment_key"),
            "Status": record.get("status"),
            "Status Reason": record.get("status_reason"),
            "Rental Requests": rental.get("requests", 0),
            "Rental Responses": rental.get("responses", 0),
            "Rental Successful Responses": rental.get("successful_responses", 0),
            "Rental Stored Observations": rental.get("stored_observations", 0),
            "Rental Usable Observations": rental.get("usable_observations", 0),
            "Reference Requests": reference.get("requests", 0),
            "Reference Responses": reference.get("responses", 0),
            "Reference Successful Responses": reference.get("successful_responses", 0),
            "Reference Stored Observations": reference.get("stored_observations", 0),
            "Reference Usable Observations": reference.get("usable_observations", 0),
            "Detail Requests": detail.get("requests", 0),
            "Detail Responses": detail.get("responses", 0),
            "Detail Stored Payloads": detail.get("stored_observations", 0),
            "Detail Matched Units After": record.get("detail_matched_units_after", 0),
            "Total Requests": record.get("requests_total", 0),
            "Total Responses Received": record.get("responses_total", 0),
            "Remaining Rental Gap": gaps.get("rental"),
            "Remaining Reference Gap": gaps.get("reference"),
            "Remaining Detail Gap": gaps.get("detail"),
            "Unrestricted Reference Count": evidence.get("unrestricted_reference_count"),
            "Supported Reference Count": evidence.get("supported_reference_count"),
            "Compatible Rental Count": evidence.get("compatible_rental_count"),
            "Matched Detail Count": evidence.get("matched_detail_count"),
            "Notes": "; ".join(record.get("notes") or []),
        })
    with (out / "targeted_collection_execution.csv").open(
        "w", encoding="utf-8", newline="",
    ) as handle:
        writer = csv.DictWriter(handle, fieldnames=TARGETED_EXECUTION_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


__all__ = [
    "TARGETED_EXECUTION_COLUMNS",
    "load_targeted_plan",
    "execute_targeted_plan",
    "apply_queue_gaps",
    "write_targeted_collection_artifacts",
]
