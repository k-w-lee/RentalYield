#!/usr/bin/env python3
"""v3.1.2 offline evidence recovery, identity audit and source inventory.

This module is read-only.  It reports what the retained local evidence can
actually prove and never upgrades a legacy normalized number into a semantic
fact.  The one genuine recovery it performs is reparsing cached detail-page
payloads with the current field-level validation (implemented in
``verification.upgrade_legacy_cached_detail``).
"""

from __future__ import annotations

import csv
import json
import os
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

import evidence
import identity
import pg_common as pgb


RECOVERY_COLUMNS = [
    "evidence_family", "source_database", "observation_id", "listing_id",
    "project_name", "original_evidence_status", "available_raw_evidence",
    "recoverable_fields", "recovered_fields", "remaining_missing_fields",
    "original_observed_at", "recovery_decision", "recovery_reason",
]

DETAIL_RECOVERY_COLUMNS = [
    "listing_id", "project_name", "detail_status", "fetched_at",
    "detail_outcome", "original_evidence_level", "fields_recovered",
    "detail_fields_matched", "detail_missing_fields",
    "detail_mismatch_fields", "detail_field_match_reason",
    "recovery_decision", "recovery_reason",
]

IDENTITY_AUDIT_COLUMNS = [
    "listing_id", "project_name", "focus_project", "recorded_state",
    "listing_region", "geographic_state", "area_name", "address",
    "source_project_id", "canonical_project_id_before",
    "canonical_project_id_after", "project_identity_status",
    "parser_version", "search_purpose", "scraped_at",
    "source_observed_at", "migration_provenance",
    "rent_association_ids", "rent_association_count",
    "rent_observation_count", "rent_association_searched_at",
    "identity_resolution",
]

ALIAS_AUDIT_COLUMNS = [
    "source_project_id", "source_canonical_id", "resolved_project_id",
    "project_names", "geographic_identities", "row_count",
    "sample_listing_ids", "decision", "reason",
    "rent_association_count", "rent_associations",
]

SOURCE_INVENTORY_COLUMNS = [
    "source_path", "source_kind", "exists", "size_bytes", "rows",
    "readable", "has_original_raw_rent_payload", "has_original_raw_sale_payload",
    "evidence_value", "notes",
]

REFERENCE_SOURCE_AUDIT_COLUMNS = [
    "listing_id", "project_name", "canonical_project_id", "state", "area_name",
    "price", "price_reference_status", "reference_basis",
    "reference_confidence", "comparable_count",
    "comp_listing_ids", "comp_unit_ids",
    "reference_source_population", "reference_source_budget_filter_status",
    "reference_source_search_purposes",
    "reference_source_acquisition_count",
    "reference_source_dedicated_count",
    "reference_source_transaction_count",
    "reference_source_historical_count",
    "reference_source_unrestricted_coverage",
    "reference_source_outside_acquisition_budget_count",
    "reference_source_observation_age_min_days",
    "reference_source_observation_age_max_days",
    "subject_search_purpose", "subject_parser_version",
    "subject_observation_age_days", "subject_observation_at",
    "reference_observation_kind", "reference_evidence_note",
]


def build_reference_source_audit(
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Per-subject source-population audit of the reference evidence.

    States the actual source of each comparable (acquisition budget-filtered,
    dedicated unrestricted asking, transaction, historical), not a claim that
    an asking price is a transaction or a valuation.
    """
    out: list[dict[str, Any]] = []
    for row in rows:
        out.append({
            "listing_id": row.get("listing_id"),
            "project_name": row.get("project_name") or "",
            "canonical_project_id": row.get("canonical_project_id") or "",
            "state": row.get("state") or "",
            "area_name": row.get("area_name") or "",
            "price": row.get("price"),
            "price_reference_status": row.get("price_reference_status") or "",
            "reference_basis": row.get("reference_basis") or "",
            "reference_confidence": row.get("reference_confidence") or "",
            "comparable_count": row.get("comparable_count") or 0,
            "comp_listing_ids": row.get("comp_listing_ids") or "",
            "comp_unit_ids": row.get("comp_unit_ids") or "",
            "reference_source_population": row.get("reference_source_population") or "",
            "reference_source_budget_filter_status": (
                row.get("reference_source_budget_filter_status") or ""
            ),
            "reference_source_search_purposes": row.get(
                "reference_source_search_purposes"
            ) or "",
            "reference_source_acquisition_count": row.get(
                "reference_source_acquisition_count"
            ) or 0,
            "reference_source_dedicated_count": row.get(
                "reference_source_dedicated_count"
            ) or 0,
            "reference_source_transaction_count": row.get(
                "reference_source_transaction_count"
            ) or 0,
            "reference_source_historical_count": row.get(
                "reference_source_historical_count"
            ) or 0,
            "reference_source_unrestricted_coverage": row.get(
                "reference_source_unrestricted_coverage"
            ),
            "reference_source_outside_acquisition_budget_count": row.get(
                "reference_source_outside_acquisition_budget_count"
            ) or 0,
            "reference_source_observation_age_min_days": row.get(
                "reference_source_observation_age_min_days"
            ),
            "reference_source_observation_age_max_days": row.get(
                "reference_source_observation_age_max_days"
            ),
            "subject_search_purpose": row.get("search_purpose") or "(legacy; absent)",
            "subject_parser_version": row.get("parser_version") or "(legacy; absent)",
            "subject_observation_age_days": row.get("sale_observation_age_days"),
            "subject_observation_at": (
                row.get("sale_scraped_at") or row.get("source_observed_at") or ""
            ),
            "reference_observation_kind": row.get("reference_evidence_kind")
            or "asking_price",
            "reference_evidence_note": (
                "Asking-price corroboration only; not a transaction, signed "
                "tenancy or verified valuation."
            ),
        })
    return out


def reference_source_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate source-population / verdict counts for metadata and report."""
    populations = Counter(
        str(row.get("reference_source_population") or "NONE") for row in rows
    )
    verdicts = Counter(
        str(row.get("price_reference_status") or "(blank)") for row in rows
    )
    supported = [
        row for row in rows
        if row.get("price_reference_status") == "SUPPORTED"
    ]
    supported_populations = Counter(
        str(row.get("reference_source_population") or "NONE") for row in supported
    )
    comp_ids: set[str] = set()
    for row in supported:
        for part in str(row.get("comp_listing_ids") or "").split(";"):
            if part.strip():
                comp_ids.add(part.strip())
    return {
        "rows": len(rows),
        "verdicts": dict(sorted(verdicts.items())),
        "subject_source_population": dict(sorted(populations.items())),
        "supported_rows": len(supported),
        "supported_by_source_population": dict(sorted(supported_populations.items())),
        "supported_distinct_comparable_ids": len(comp_ids),
        "supported_with_unrestricted_reference_coverage": sum(
            1 for row in supported
            if bool(row.get("reference_source_unrestricted_coverage"))
        ),
        "dedicated_unrestricted_reference_observations_in_rows": sum(
            int(row.get("reference_source_dedicated_count") or 0) for row in rows
        ),
        "transaction_reference_observations_in_rows": sum(
            int(row.get("reference_source_transaction_count") or 0) for row in rows
        ),
        "acquisition_reference_observations_in_rows": sum(
            int(row.get("reference_source_acquisition_count") or 0) for row in rows
        ),
        "historical_reference_observations_in_rows": sum(
            int(row.get("reference_source_historical_count") or 0) for row in rows
        ),
        "supported_with_acquisition_budget_filtered_only": sum(
            1 for row in supported
            if (row.get("reference_source_population") or "")
            == "ACQUISITION_BUDGET_FILTERED_ONLY"
        ),
        "supported_with_material_low_anomaly_flag": sum(
            1 for row in supported
            if bool(row.get("small_sample_review_triggered"))
            or bool(row.get("cluster_review"))
            or (
                row.get("price_anomaly_pct") not in (None, "")
                and float(row.get("price_anomaly_pct") or 0) >= 25
            )
        ),
    }


def _connect_ro(path: str | Path) -> sqlite3.Connection | None:
    try:
        return sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def _safe_count(conn: sqlite3.Connection | None, table: str) -> int | None:
    if conn is None:
        return None
    try:
        return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    except sqlite3.Error:
        return None


def _db_counts(path: str | Path, tables: Iterable[str]) -> dict[str, int]:
    conn = _connect_ro(path)
    if conn is None:
        return {}
    out: dict[str, int] = {}
    try:
        for table in tables:
            count = _safe_count(conn, table)
            if count is not None:
                out[table] = count
    finally:
        conn.close()
    return out


def build_source_inventory(project_root: str | Path) -> list[dict[str, Any]]:
    """Inventory every local database/backup/raw source considered."""
    root = Path(project_root)
    rows: list[dict[str, Any]] = []
    specs = [
        ("scrape_state.db", "production_sale_db", "sale_listings",
         "sale acquisition rows; raw card metadata only on 3.1.1 rows"),
        ("rent_cache.db", "production_rent_db", "rent_observations",
         "current rent cache; 12,944 legacy_v2_unverified observations"),
        ("market_history.db", "production_history_db", "listing_snapshots",
         "recovered production history + cached detail payload layer"),
        ("scrape_state.v1-backup-20261216T152235Z.db",
         "original_sale_backup", "sale_listings",
         "legacy sale rows; no raw card payload/listing_meta_json"),
        ("scrape_state.v311-backup-20261216T165910Z.db",
         "original_sale_backup", "sale_listings",
         "pre-partial sale snapshot; no raw card payload"),
        ("scrape_state.v311-backup-20261216T174249Z.db",
         "original_sale_backup", "sale_listings",
         "same row count as current; no new raw payload"),
        ("rent_cache.v1-backup-20261216T101753Z.db",
         "original_rent_cache_backup", "rent_project_listings",
         "v1 normalized listings/cache only; no whole-unit/term/frequency provenance"),
        ("rent_cache.v2-backup-20261216T152235Z.db",
         "original_rent_cache_backup", "rent_project_listings",
         "v2 normalized listings; no raw price fields/parser hash/evidence fields"),
        ("rent_cache.v3-backup-20261216T155352Z.db",
         "empty_rent_cache_backup", "rent_observations",
         "zero-byte file (empty backup); contains no observations"),
        ("rent_cache.v311-backup-20261216T165910Z.db",
         "rent_cache_backup", "rent_observations",
         "same 12,944 legacy_v2_unverified rows; no raw rent payload"),
        ("rent_cache.v311-backup-20261216T174249Z.db",
         "rent_cache_backup", "rent_observations",
         "same 12,944 legacy_v2_unverified rows; no raw rent payload"),
        ("rent_cache.v4-backup-20261216T172123Z.db",
         "rent_cache_backup", "rent_observations",
         "pre-v5 copy of the same legacy observations; no raw rent payload"),
        ("market_history.v1-backup-20261216T152237Z.db",
         "history_backup", "listing_details",
         "same detail cache population as production history (379 payloads)"),
        ("market_history.v2-backup-20261216T172126Z.db",
         "history_backup", "listing_details",
         "same detail cache population; no additional evidence"),
        ("market_history.v311-backup-20261216T165910Z.db",
         "history_backup", "listing_details",
         "same detail cache population; no additional evidence"),
        ("market_history.corrupt-original-20261216T174249Z.db",
         "recovered_corrupt_history_original", "listing_details",
         "damaged history source; preserved for audit; no readable new evidence"),
        ("pilot/scrape_state.db", "isolated_pilot_sale_db", "sale_listings",
         "298 acquisition + 294 dedicated reference observations; isolated pilot only"),
        ("pilot/rent_cache.db", "isolated_pilot_rent_db", "rent_observations",
         "434 provenance-bearing pilot rent observations for 20 projects; not auto-promoted"),
        ("pilot/market_history.db", "isolated_pilot_history_db", "listing_details",
         "72 active detail payloads + 6 pilot calculation runs; pilot history kept separate"),
    ]
    for relative, kind, table, note in specs:
        path = root / relative
        counts = _db_counts(path, [
            table, "runs", "sale_reference_listings", "sale_rejected_listings",
            "listing_details", "verification_cache", "collection_generations",
        ]) if path.exists() and path.stat().st_size else {}
        rows.append({
            "source_path": relative,
            "source_kind": kind,
            "exists": path.exists(),
            "size_bytes": path.stat().st_size if path.exists() else 0,
            "rows": "; ".join(f"{key}={value}" for key, value in counts.items()),
            "readable": bool(counts) or (path.exists() and path.stat().st_size == 0),
            "has_original_raw_rent_payload": False,
            "has_original_raw_sale_payload": relative.startswith("pilot/"),
            "evidence_value": (
                "NO_RAW_PAYLOAD"
                if "rent" in kind and "pilot" not in kind
                else "ISOLATED_PILOT_RAW_PAYLOAD" if kind.startswith("isolated_pilot")
                else "RETAINED_STRUCTURED_EVIDENCE"
            ),
            "notes": note,
        })
    raw_dir = root / "pilot" / "output" / "raw_samples"
    raw_files = sorted(raw_dir.glob("*.json")) if raw_dir.exists() else []
    rows.append({
        "source_path": "pilot/output/raw_samples",
        "source_kind": "isolated_pilot_raw_search_pages",
        "exists": raw_dir.exists(),
        "size_bytes": sum(p.stat().st_size for p in raw_files),
        "rows": f"files={len(raw_files)}",
        "readable": True,
        "has_original_raw_rent_payload": False,
        "has_original_raw_sale_payload": bool(raw_files),
        "evidence_value": "ISOLATED_PILOT_RAW_PAYLOAD",
        "notes": (
            "26 retained acquisition/reference search-page JSON samples; "
            "no production rent raw payload or production detail HTML"
        ),
    })
    return rows


def _missing_rent_fields() -> str:
    return (
        "whole_unit_status; rental_term_status; rental_frequency; "
        "price_semantic_status; area_unit_status; area_source_value; "
        "area_source_unit; raw_price_primary; raw_price_fallback; "
        "raw_price_display; price_field_path; currency; payment_frequency; "
        "price_qualifier; price_semantic_type; parser_version; "
        "source_payload_hash; source_observed_at"
    )


def build_rent_recovery_rows(rent_db: str) -> list[dict[str, Any]]:
    """One honest row per current production rent observation."""
    conn = sqlite3.connect(rent_db)
    conn.row_factory = sqlite3.Row
    try:
        observations = conn.execute(
            "SELECT o.*, a.project_name AS association_project_name "
            "FROM rent_observations o LEFT JOIN rent_listing_projects a "
            "ON a.listing_id = o.listing_id "
            "ORDER BY o.listing_id"
        ).fetchall()
    finally:
        conn.close()
    rows: list[dict[str, Any]] = []
    for row in observations:
        data = dict(row)
        raw_fields = [
            key for key in (
                "raw_price_primary", "raw_price_fallback", "raw_price_display",
                "price_field_path", "parser_version", "source_payload_hash",
                "source_observed_at", "area_source_value", "area_source_unit",
            )
            if data.get(key) not in (None, "")
        ]
        has_any_raw = bool(raw_fields)
        rows.append({
            "evidence_family": "rent_observation",
            "source_database": "rent_cache.db:rent_observations",
            "observation_id": f"rent:{data.get('listing_id')}",
            "listing_id": data.get("listing_id"),
            "project_name": data.get("association_project_name")
            or data.get("project_title") or "",
            "original_evidence_status": data.get("evidence_status") or "legacy_v2_unverified",
            "available_raw_evidence": (
                "retained_raw_fields=" + "; ".join(raw_fields)
                if has_any_raw
                else "none: normalized legacy row only; evidence_status=legacy_v2_unverified, "
                     "source_evidence=legacy_v3_migration; raw_price_*/parser_version/"
                     "source_payload_hash/source_observed_at absent; "
                     "whole_unit/rental_term/frequency/area_unit unknown"
            ),
            "recoverable_fields": "",
            "recovered_fields": "",
            "remaining_missing_fields": _missing_rent_fields(),
            "original_observed_at": data.get("observed_at") or "",
            "recovery_decision": "UNRESOLVED_LEGACY_PROVENANCE_MISSING",
            "recovery_reason": (
                "No original rental payload/raw price/parser provenance was retained. "
                "The legacy cache contains normalized numbers only; whole-unit, "
                "rental term, payment frequency and area units cannot be proven and "
                "are not inferred from price magnitude."
            ),
        })
    return rows


def _status_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def build_sale_recovery_rows(
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Recovery decisions for every current sale observation.

    ``rows`` are the fully evaluated v3 rows (after cached-detail restoration)
    so the recovered detail-field evidence is visible.
    """
    out: list[dict[str, Any]] = []
    for row in rows:
        listing_id = row.get("listing_id")
        parser = str(row.get("parser_version") or "")
        legacy = (not parser) or ("legacy" in parser.lower())
        detail_matched = bool(row.get("detail_fields_matched"))
        reparsed = bool(row.get("detail_reparsed_from_cached_payload"))
        observations = str(row.get("detail_observed_listing_id") or "")
        states = row.get("detail_field_states")
        if isinstance(states, str):
            try:
                states = json.loads(states)
            except Exception:
                states = {}
        matched_fields = []
        if isinstance(states, Mapping):
            matched_fields = sorted(
                key for key, value in states.items()
                if isinstance(value, Mapping)
                and str(value.get("state") or "").upper() == "MATCHED"
            )
        if not legacy and not (detail_matched and reparsed):
            decision = "NO_RECOVERY_REQUIRED_CURRENT_PARSER_PROVENANCE"
            reason = "Row retains 3.1.1 parser provenance and listing_meta_json."
            available = "retained listing_meta_json + raw price/area/parser fields"
            recoverable = ""
            recovered = ""
            remaining = ""
        elif detail_matched and reparsed:
            decision = "RECOVERED_FROM_CACHED_DETAIL_PAYLOAD"
            reason = (
                "Original cached detail payload reparsed with the current validated "
                "price/area/bedroom parsers; mandatory detail fields now match "
                "and the original fetched_at timestamp is preserved."
            )
            available = "cached detail payload (payload_json; original fetched_at/content_hash)"
            recoverable = "; ".join(matched_fields)
            recovered = recoverable
            remaining = (
                "rental evidence (compatible whole-unit monthly rent) remains absent; "
                "sale transaction/area-unit semantics remain unconfirmed without detail "
                "or raw card provenance"
            )
        elif legacy:
            decision = "UNRESOLVED_LEGACY_PROVENANCE_MISSING"
            reason = (
                "No raw sale-card payload retained (listing_meta_json/raw price/"
                "parser_version/transaction type absent in current and backup DBs); "
                "the normalized legacy row cannot prove sale semantics or area unit."
            )
            available = (
                "cached_detail_payload (not fully matching)"
                if row.get("detail_fetched_at") else "none"
            )
            recoverable = ""
            recovered = ""
            remaining = (
                "transaction_type; transaction_type_status; area_unit_status; "
                "area_source_value; area_source_unit; raw_price_primary; "
                "raw_price_display; price_field_path; parser_version; "
                "source_payload_hash; source_observed_at; price_semantic provenance"
            )
        else:
            decision = "NO_RECOVERY_REQUIRED_CURRENT_PARSER_PROVENANCE"
            reason = "No missing sale provenance for this row."
            available = "retained listing_meta_json + raw price/area/parser fields"
            recoverable = ""
            recovered = ""
            remaining = ""
        out.append({
            "evidence_family": "sale_observation",
            "source_database": "scrape_state.db:sale_listings",
            "observation_id": f"sale:{listing_id}",
            "listing_id": listing_id,
            "project_name": row.get("project_name") or "",
            "original_evidence_status": (
                "legacy_provenance_missing"
                if legacy else "current_parser_3.1.1"
            ),
            "available_raw_evidence": available,
            "recoverable_fields": recoverable,
            "recovered_fields": recovered,
            "remaining_missing_fields": remaining,
            "original_observed_at": (
                row.get("sale_scraped_at") or row.get("source_observed_at") or ""
            ),
            "recovery_decision": decision,
            "recovery_reason": reason,
        })
    return out


def build_cached_detail_audit(
    rows: list[dict[str, Any]], history_db: str,
) -> list[dict[str, Any]]:
    """Audit every cached detail payload, including those not matched."""
    conn = sqlite3.connect(history_db)
    conn.row_factory = sqlite3.Row
    try:
        try:
            detail_rows = conn.execute(
                "SELECT listing_id, status, fetched_at FROM listing_details"
            ).fetchall()
        except sqlite3.Error:
            detail_rows = []
    finally:
        conn.close()
    by_id = {str(row.get("listing_id")): row for row in rows}
    out: list[dict[str, Any]] = []
    for detail in detail_rows:
        listing_id = str(detail["listing_id"])
        row = by_id.get(listing_id)
        if row is None:
            out.append({
                "listing_id": listing_id, "project_name": "",
                "detail_status": detail["status"],
                "fetched_at": detail["fetched_at"],
                "detail_outcome": "", "original_evidence_level": "",
                "fields_recovered": "", "detail_fields_matched": False,
                "detail_missing_fields": "", "detail_mismatch_fields": "",
                "detail_field_match_reason": "no matching current sale row",
                "recovery_decision": "UNMATCHED_CACHE_ROW",
                "recovery_reason": "Cached detail listing_id is not in current sale snapshot.",
            })
            continue
        matched = bool(row.get("detail_fields_matched"))
        reparsed = bool(row.get("detail_reparsed_from_cached_payload"))
        states = row.get("detail_field_states")
        if isinstance(states, str):
            try:
                states = json.loads(states)
            except Exception:
                states = {}
        fields_recovered = []
        if isinstance(states, Mapping) and reparsed:
            fields_recovered = sorted(
                key for key, value in states.items()
                if isinstance(value, Mapping)
                and str(value.get("state") or "").upper() == "MATCHED"
            )
        if detail["status"] != "active":
            decision = "INACTIVE_CACHE_NO_RECOVERY"
            reason = "Detail page is removed/inactive; nothing can be promoted."
        elif matched and reparsed:
            decision = "RECOVERED_CACHED_DETAIL_FIELDS"
            reason = "Current parser fields recovered from original cached payload."
        elif matched:
            decision = "ALREADY_MATCHED"
            reason = "Cached detail already satisfied the current field-level gate."
        else:
            decision = "UNRESOLVED_DETAIL_MISMATCH_OR_MISSING"
            reason = (
                "Cached payload lacks a mandatory field or contradicts the card; "
                "it remains unresolved and cannot be promoted."
            )
        out.append({
            "listing_id": listing_id,
            "project_name": row.get("project_name") or "",
            "detail_status": detail["status"],
            "fetched_at": detail["fetched_at"],
            "detail_outcome": row.get("detail_outcome") or "",
            "original_evidence_level": (
                row.get("_original_evidence_level") or row.get("evidence_level") or ""
            ),
            "fields_recovered": "; ".join(fields_recovered),
            "detail_fields_matched": matched,
            "detail_missing_fields": row.get("detail_missing_fields") or "",
            "detail_mismatch_fields": row.get("detail_mismatch_fields") or "",
            "detail_field_match_reason": row.get("detail_field_match_reason") or "",
            "recovery_decision": decision,
            "recovery_reason": reason,
        })
    return out


def build_recovery_rows(
    sale_rows: list[dict[str, Any]], rent_db: str,
) -> list[dict[str, Any]]:
    return build_rent_recovery_rows(rent_db) + build_sale_recovery_rows(sale_rows)


def _rent_associations(rent_db: str, canonical_project_id: str) -> tuple[list[str], int, str]:
    if not canonical_project_id:
        return [], 0, ""
    conn = sqlite3.connect(rent_db)
    conn.row_factory = sqlite3.Row
    try:
        ids = [
            str(row[0]) for row in conn.execute(
                "SELECT DISTINCT listing_id FROM rent_listing_projects "
                "WHERE canonical_project_id = ? ORDER BY listing_id",
                (canonical_project_id,),
            )
        ]
        count = int(conn.execute(
            "SELECT COUNT(*) FROM rent_observations o JOIN rent_listing_projects a "
            "ON a.listing_id=o.listing_id WHERE a.canonical_project_id = ?",
            (canonical_project_id,),
        ).fetchone()[0] or 0)
        searched = conn.execute(
            "SELECT searched_at FROM rent_project_searches "
            "WHERE canonical_project_id = ?", (canonical_project_id,),
        ).fetchone()
    except sqlite3.Error:
        ids, count, searched = [], 0, None
    finally:
        conn.close()
    return ids, count, str(searched[0]) if searched else ""


def build_identity_audit(
    state_db: str, rent_db: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return focused identity rows and the full conservative-alias audit."""
    conn = sqlite3.connect(state_db)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(row) for row in conn.execute("SELECT * FROM sale_listings")]
    finally:
        conn.close()
    # Reconstruct the pre-alias canonical and the conservative post-alias ID.
    for row in rows:
        if row.get("canonical_project_id"):
            row["_before"] = row["canonical_project_id"]
        else:
            row["_before"] = identity.canonical_project_id(
                row.get("project_name", ""), row.get("state", ""),
            )
    working = [dict(row) for row in rows]
    mapping, alias_audit = identity.conservative_source_aliases(working)
    after_by_id = {str(row.get("listing_id")): row for row in working}
    focus_names = {"sunway geo residence", "trx residences"}
    focus_ids = {"501310464", "502492948", "502379806", "501060566", "501048012"}
    focus_rows: list[dict[str, Any]] = []
    for row in rows:
        after = after_by_id[str(row.get("listing_id"))]
        is_marketing = pgb.is_marketing_title(str(row.get("project_name") or ""))
        unresolved_after = str(after.get("canonical_project_id") or "").startswith("source::")
        focus = (
            str(row.get("listing_id")) in focus_ids
            or str(row.get("project_name") or "").strip().lower() in focus_names
            or is_marketing
            or unresolved_after
        )
        canonical_after = after.get("canonical_project_id") or identity.canonical_project_id(
            row.get("project_name", ""), identity.geographic_state(row),
        )
        assoc_ids, obs_count, searched_at = _rent_associations(rent_db, canonical_after)
        legacy = not row.get("parser_version") or not row.get("search_purpose")
        identity_resolution = (
            "ALIASED_FROM_SOURCE_ID" if after.get("_identity_alias_applied")
            else "LEGACY_NAME_GEOCITY" if legacy
            else "NAME_GEOGRAPHY_NO_SOURCE_ID" if not row.get("source_project_id")
            else "SOURCE_ID_UNRESOLVED_AMBIGUOUS"
        )
        if not focus:
            continue
        focus_rows.append({
            "listing_id": row.get("listing_id"),
            "project_name": row.get("project_name") or "",
            "focus_project": (
                "MARKETING_COPY_UNRESOLVED" if is_marketing
                else "Sunway Geo Residence"
                if "sunway geo" in str(row.get("project_name") or "").lower()
                else "TRX Residences"
                if "trx residences" in str(row.get("project_name") or "").lower()
                else "UNRESOLVED_SOURCE_ID"
                if unresolved_after
                else str(row.get("project_name") or "")
            ),
            "recorded_state": row.get("state") or "",
            "listing_region": row.get("listing_region") or "",
            "geographic_state": identity.geographic_state(row),
            "area_name": row.get("area_name") or "",
            "address": row.get("address") or "",
            "source_project_id": row.get("source_project_id") or "",
            "canonical_project_id_before": row.get("_before") or "",
            "canonical_project_id_after": canonical_after,
            "project_identity_status": row.get("project_identity_status") or (
                "LEGACY_DERIVED" if not row.get("project_identity_status") else ""
            ),
            "parser_version": row.get("parser_version") or "(legacy; absent)",
            "search_purpose": row.get("search_purpose") or "(legacy; absent)",
            "scraped_at": row.get("scraped_at") or "",
            "source_observed_at": row.get("source_observed_at") or "",
            "migration_provenance": (
                "legacy scrape_state row (no parser_version/raw payload; scraped "
                + str(row.get("scraped_at") or "")
                if legacy else (
                    "v3.1.1 partial acquisition (parser_version=3.1.1; "
                    "source_payload_hash present)"
                )
            ),
            "rent_association_ids": "; ".join(assoc_ids[:20]),
            "rent_association_count": obs_count,
            "rent_observation_count": obs_count,
            "rent_association_searched_at": searched_at,
            "identity_resolution": identity_resolution,
        })
    focus_rows.sort(key=lambda r: (
        str(r.get("focus_project") or ""), str(r.get("listing_id") or "")
    ))
    return focus_rows, alias_audit


def write_csv(path: str | Path, rows: list[dict[str, Any]], columns: list[str]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def recovery_summary(
    recovery_rows: list[dict[str, Any]], detail_audit: list[dict[str, Any]],
) -> dict[str, Any]:
    rent = [row for row in recovery_rows if row.get("evidence_family") == "rent_observation"]
    sale = [row for row in recovery_rows if row.get("evidence_family") == "sale_observation"]
    sale_legacy = [
        row for row in sale
        if row.get("original_evidence_status") == "legacy_provenance_missing"
    ]
    recovered = [
        row for row in recovery_rows
        if str(row.get("recovery_decision") or "").startswith("RECOVERED")
    ]
    detail_recovered = [
        row for row in detail_audit
        if row.get("recovery_decision") == "RECOVERED_CACHED_DETAIL_FIELDS"
    ]
    return {
        "rent_observations_total": len(rent),
        "rent_observations_recoverable": sum(
            1 for row in rent if row.get("recoverable_fields")
        ),
        "rent_observations_unresolved_legacy_provenance": sum(
            1 for row in rent
            if row.get("recovery_decision") == "UNRESOLVED_LEGACY_PROVENANCE_MISSING"
        ),
        "sale_observations_total": len(sale),
        "legacy_sale_observations_missing_provenance": len(sale_legacy),
        "sale_observations_recovered_from_cached_detail": sum(
            1 for row in sale if row.get("recovery_decision") == "RECOVERED_FROM_CACHED_DETAIL_PAYLOAD"
        ),
        "cached_detail_payloads_total": len(detail_audit),
        "cached_detail_payloads_recovered": len(detail_recovered),
        "recovery_rows_total": len(recovery_rows),
        "recovered_rows_total": len(recovered),
        "recoverable_rows_total": sum(
            1 for row in recovery_rows
            if row.get("recoverable_fields") or row.get("recovered_fields")
        ),
    }


def write_recovery_artifacts(
    root: str | Path, output_dir: str | Path,
    sale_rows: list[dict[str, Any]], *,
    state_db: str | None = None, rent_db: str | None = None,
    history_db: str | None = None, config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Write the v3.1.2 recovery, identity and source-inventory CSVs."""
    root = Path(root)
    out_dir = Path(output_dir)
    state_db = str(state_db or root / "scrape_state.db")
    rent_db = str(rent_db or root / "rent_cache.db")
    history_db = str(history_db or root / "market_history.db")
    recovery = build_recovery_rows(sale_rows, rent_db)
    detail_audit = build_cached_detail_audit(sale_rows, history_db)
    focus, alias_audit = build_identity_audit(state_db, rent_db)
    inventory = build_source_inventory(root)
    write_csv(out_dir / "evidence_recovery_report.csv", recovery, RECOVERY_COLUMNS)
    write_csv(out_dir / "cached_detail_recovery_audit.csv", detail_audit,
              DETAIL_RECOVERY_COLUMNS)
    write_csv(out_dir / "project_identity_audit.csv", focus, IDENTITY_AUDIT_COLUMNS)
    write_csv(out_dir / "project_identity_alias_audit.csv", alias_audit,
              ALIAS_AUDIT_COLUMNS)
    write_csv(out_dir / "evidence_source_inventory.csv", inventory,
              SOURCE_INVENTORY_COLUMNS)
    summary = recovery_summary(recovery, detail_audit)
    pilot_rows, pilot_summary = build_pilot_import_audit(
        root, state_db, rent_db, config,
    )
    write_csv(out_dir / "pilot_import_audit.csv", pilot_rows,
              PILOT_IMPORT_AUDIT_COLUMNS)
    summary["pilot_import_audit"] = pilot_summary
    (out_dir / "evidence_recovery_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8",
    )
    return {
        "summary": summary,
        "pilot_import_audit_rows": pilot_rows,
        "pilot_import_summary": pilot_summary,
        "recovery_rows": recovery,
        "detail_audit_rows": detail_audit,
        "identity_audit_rows": focus,
        "identity_alias_audit_rows": alias_audit,
        "source_inventory_rows": inventory,
    }


PILOT_IMPORT_AUDIT_COLUMNS = [
    "pilot_listing_id", "pilot_project_name", "pilot_canonical_project_id",
    "production_canonical_project_id", "rent", "bedrooms", "area_sqft",
    "observed_at", "age_days", "evidence_status", "whole_unit_status",
    "rental_frequency", "rental_term_status", "area_unit_status",
    "parser_version", "source_payload_hash_present",
    "identity_status", "freshness_status", "provenance_status",
    "duplicate_status", "compatibility_status", "import_verdict",
    "failure_reasons", "import_note",
]


def build_pilot_import_audit(
    project_root: str | Path, production_state_db: str,
    production_rent_db: str, config: Mapping[str, Any] | None = None,
    *, now: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Verify (but never automatically apply) isolated pilot observations.

    The audit checks canonical identity against production (never a display
    name alone), freshness, retained provenance, duplicate status and whether
    a compatible production sale segment exists.  Nothing is inserted into a
    production table and no pilot history run is copied; an explicit operator
    import decision remains required for any future apply step.
    """
    root = Path(project_root)
    pilot_rent_db = root / "pilot" / "rent_cache.db"
    pilot_state_db = root / "pilot" / "scrape_state.db"
    pilot_history_db = root / "pilot" / "market_history.db"
    if not pilot_rent_db.exists() or not Path(production_state_db).exists():
        return [], {"available": False, "reason": "pilot or production database missing"}
    current = now or datetime.now(timezone.utc)
    cfg = config or {}
    max_rent_age = float(cfg.get("data_quality", {}).get("max_rent_age_days", 30))
    area_tol = float(cfg.get("rent_matching", {}).get("area_tolerance_pct", 20)) / 100.0
    # Production canonical IDs after the conservative source-ID migration.
    conn = sqlite3.connect(production_state_db)
    conn.row_factory = sqlite3.Row
    try:
        sale_rows = [dict(row) for row in conn.execute(
            "SELECT listing_id, project_name, state, listing_region, "
            "source_project_id, canonical_project_id, bedrooms, area_sqft "
            "FROM sale_listings"
        )]
    finally:
        conn.close()
    for row in sale_rows:
        if not row.get("canonical_project_id"):
            row["canonical_project_id"] = identity.canonical_project_id(
                row.get("project_name", ""), row.get("state", ""),
            )
    mapping, _ = identity.conservative_source_aliases(sale_rows)
    for row in sale_rows:
        row["canonical_project_id"] = mapping.get(
            row.get("canonical_project_id") or "",
            row.get("canonical_project_id") or "",
        )
    production_projects = {
        str(row.get("canonical_project_id") or "") for row in sale_rows
        if row.get("canonical_project_id")
    }
    by_project: dict[str, list[dict[str, Any]]] = {}
    for row in sale_rows:
        by_project.setdefault(str(row.get("canonical_project_id") or ""), []).append(row)
    # Existing production rent IDs and their evidence status for duplicate
    # verification.
    conn = sqlite3.connect(production_rent_db)
    conn.row_factory = sqlite3.Row
    try:
        production_rent = {
            str(row["listing_id"]): dict(row)
            for row in conn.execute(
                "SELECT listing_id, rent, evidence_status, whole_unit_status "
                "FROM rent_observations"
            )
        }
    except sqlite3.Error:
        production_rent = {}
    finally:
        conn.close()
    conn = sqlite3.connect(str(pilot_rent_db))
    conn.row_factory = sqlite3.Row
    try:
        pilot_rows = [dict(row) for row in conn.execute(
            "SELECT o.*, a.canonical_project_id, a.project_name "
            "FROM rent_observations o JOIN rent_listing_projects a "
            "ON a.listing_id = o.listing_id"
        )]
        pilot_run_rows = _safe_count(conn, "rent_observations") or 0
    finally:
        conn.close()
    audit_rows: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()
    for row in pilot_rows:
        listing_id = str(row.get("listing_id"))
        pilot_project = str(row.get("canonical_project_id") or "")
        project_name = str(row.get("project_name") or row.get("project_title") or "")
        region = str(row.get("region") or "")
        target = mapping.get(pilot_project)
        if not target:
            candidate = identity.canonical_project_id(project_name, region)
            target = candidate if candidate in production_projects else ""
        identity_ok = bool(target and target in production_projects)
        age = evidence.age_days(row.get("observed_at"), now=current)
        freshness_ok = age is not None and age <= max_rent_age
        provenance_ok = bool(
            str(row.get("evidence_status") or "").lower() == "current"
            and str(row.get("parser_version") or "").strip()
            and str(row.get("source_payload_hash") or "").strip()
            and str(row.get("source_evidence") or "").strip()
            and str(row.get("price_semantic_status") or "").upper() == "SUPPORTED"
            and str(row.get("whole_unit_status") or "").lower() == "whole"
            and str(row.get("rental_frequency") or "").lower() == "monthly"
            and str(row.get("rental_term_status") or "").lower()
            not in {"", "unknown", "short_term", "short-term"}
            and str(row.get("area_unit_status") or "").lower()
            in {"sqft", "sqm_converted", "converted_sqm"}
        )
        existing = production_rent.get(listing_id)
        duplicate_status = "NEW_LISTING_ID"
        duplicate_ok = True
        if existing is not None:
            try:
                same_rent = abs(float(existing.get("rent") or 0) - float(row.get("rent") or 0)) <= 0.01
            except (TypeError, ValueError):
                same_rent = False
            if not same_rent:
                duplicate_status = "EXISTING_ID_RENT_CONFLICT"
                duplicate_ok = False
            elif str(existing.get("evidence_status") or "").lower().startswith("legacy"):
                duplicate_status = "LEGACY_PRODUCTION_ROW_UPGRADE_CANDIDATE"
            else:
                duplicate_status = "EXISTING_CURRENT_EVIDENCE"
        compatible = False
        if identity_ok:
            for sale in by_project.get(target, []):
                try:
                    same_beds = (
                        sale.get("bedrooms") is not None
                        and int(float(sale["bedrooms"])) == int(float(row.get("bedrooms") or -1))
                    )
                    sarea = float(sale.get("area_sqft") or 0)
                    parea = float(row.get("area_sqft") or 0)
                except (TypeError, ValueError):
                    continue
                if same_beds and sarea > 0 and parea > 0 and abs(sarea - parea) <= sarea * area_tol:
                    compatible = True
                    break
        failures: list[str] = []
        if not identity_ok:
            failures.append("PROJECT_IDENTITY_NOT_ESTABLISHED_IN_PRODUCTION")
        if not freshness_ok:
            failures.append("RENT_OBSERVATION_EXPIRED_OR_DATE_UNKNOWN")
        if not provenance_ok:
            failures.append("RENT_PROVENANCE_INCOMPLETE")
        if not duplicate_ok:
            failures.append("EXISTING_PRODUCTION_RENT_CONFLICT")
        if not compatible:
            failures.append("NO_COMPATIBLE_PRODUCTION_SALE_SEGMENT")
        verdict = (
            "ELIGIBLE_FOR_EXPLICIT_IMPORT_REVIEW" if not failures
            else "NOT_ELIGIBLE"
        )
        counts[verdict] += 1
        audit_rows.append({
            "pilot_listing_id": row.get("listing_id"),
            "pilot_project_name": project_name,
            "pilot_canonical_project_id": pilot_project,
            "production_canonical_project_id": target,
            "rent": row.get("rent"),
            "bedrooms": row.get("bedrooms"),
            "area_sqft": row.get("area_sqft"),
            "observed_at": row.get("observed_at"),
            "age_days": round(age, 2) if age is not None else None,
            "evidence_status": row.get("evidence_status"),
            "whole_unit_status": row.get("whole_unit_status"),
            "rental_frequency": row.get("rental_frequency"),
            "rental_term_status": row.get("rental_term_status"),
            "area_unit_status": row.get("area_unit_status"),
            "parser_version": row.get("parser_version"),
            "source_payload_hash_present": bool(row.get("source_payload_hash")),
            "identity_status": "MATCHED_CANONICAL_PROJECT" if identity_ok else "UNRESOLVED",
            "freshness_status": "FRESH" if freshness_ok else "STALE",
            "provenance_status": "COMPLETE" if provenance_ok else "INCOMPLETE",
            "duplicate_status": duplicate_status,
            "compatibility_status": "COMPATIBLE_SEGMENT" if compatible else "NO_COMPATIBLE_SEGMENT",
            "import_verdict": verdict,
            "failure_reasons": "; ".join(failures),
            "import_note": (
                "ISOLATED PILOT EVIDENCE — NOT IMPORTED. Export only; an explicit "
                "operator evidence-import decision is required. Pilot history is "
                "not production history."
            ),
        })
    history_runs = None
    if Path(pilot_history_db).exists():
        hconn = sqlite3.connect(str(pilot_history_db))
        try:
            history_runs = int(hconn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
        except sqlite3.Error:
            history_runs = None
        finally:
            hconn.close()
    summary = {
        "available": True,
        "pilot_rent_observations": len(pilot_rows),
        "pilot_history_runs_kept_separate": history_runs,
        "production_history_touched": False,
        "production_rows_imported": 0,
        "verdicts": dict(sorted(counts.items())),
        "eligible_for_explicit_import_review": counts.get(
            "ELIGIBLE_FOR_EXPLICIT_IMPORT_REVIEW", 0
        ),
        "note": (
            "This is a verification audit only. No pilot observation was "
            "inserted into production and no pilot history run was copied."
        ),
    }
    return audit_rows, summary


def write_reference_source_artifacts(
    rows: list[dict[str, Any]], output_dir: str | Path,
) -> dict[str, Any]:
    out_dir = Path(output_dir)
    audit = build_reference_source_audit(rows)
    write_csv(
        out_dir / "reference_source_population_audit.csv", audit,
        REFERENCE_SOURCE_AUDIT_COLUMNS,
    )
    summary = reference_source_summary(rows)
    (out_dir / "reference_source_population_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8",
    )
    return {"rows": audit, "summary": summary}


__all__ = [
    "build_source_inventory",
    "build_rent_recovery_rows",
    "build_sale_recovery_rows",
    "build_cached_detail_audit",
    "build_recovery_rows",
    "build_identity_audit",
    "recovery_summary",
    "write_recovery_artifacts",
    "RECOVERY_COLUMNS",
    "DETAIL_RECOVERY_COLUMNS",
    "IDENTITY_AUDIT_COLUMNS",
    "ALIAS_AUDIT_COLUMNS",
    "SOURCE_INVENTORY_COLUMNS",
    "REFERENCE_SOURCE_AUDIT_COLUMNS",
    "PILOT_IMPORT_AUDIT_COLUMNS",
    "build_pilot_import_audit",
    "build_reference_source_audit",
    "reference_source_summary",
    "write_reference_source_artifacts",
]
