#!/usr/bin/env python3
"""Persistent marketplace snapshots, unit identity and verification caches.

The v3 database is append-only for listing observations. Re-running the same
day creates another run, but historical aggregation selects one completed run
per calendar month, so repeated executions never become extra "months" of
history. Detail pages and DeepSeek responses are cached by content hash.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

import identity

SCHEMA_VERSION = 3
QUALIFYING_OBSERVATION_MODES = {
    "full", "FULL_REFRESH", "PARTIAL_REFRESH", "partial",
}
NON_OBSERVATION_MODES = {
    "rescore", "RESCORE_ONLY", "RENT_ONLY", "REFERENCE_ONLY", "PILOT",
}
KUALA_LUMPUR = ZoneInfo("Asia/Kuala_Lumpur")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def snapshot_date_today() -> str:
    return datetime.now(KUALA_LUMPUR).date().isoformat()


def new_run_id() -> str:
    return (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-" + uuid.uuid4().hex[:8]
    )


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def create_history_schema(db_path: str) -> None:
    """Create/migrate the append-only history database."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        existing = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if version < SCHEMA_VERSION and existing:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            src = Path(db_path)
            backup = src.with_name(f"{src.stem}.v{version}-backup-{stamp}{src.suffix}")
            try:
                import shutil
                shutil.copy2(src, backup)
            except Exception:
                backup = None
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                snapshot_date TEXT NOT NULL,
                snapshot_month TEXT NOT NULL,
                started_at TEXT,
                completed_at TEXT,
                completed INTEGER NOT NULL DEFAULT 0,
                mode TEXT,
                notes TEXT,
                run_kind TEXT,
                source_snapshot_id TEXT,
                observation_period TEXT,
                sale_source_watermark TEXT,
                rent_source_watermark TEXT,
                evidence_coverage TEXT,
                data_quality_version TEXT,
                financial_model_version TEXT,
                configuration_hash TEXT,
                qualifying_history_observation INTEGER NOT NULL DEFAULT 0,
                collection_generation TEXT,
                collection_scope TEXT,
                observation_ids_hash TEXT,
                sale_observation_ids_hash TEXT,
                rent_observation_ids_hash TEXT,
                source_data_hash TEXT,
                evidence_completeness TEXT,
                is_new_observation INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS listing_snapshots (
                run_id TEXT NOT NULL,
                snapshot_date TEXT NOT NULL,
                snapshot_month TEXT NOT NULL,
                listing_id INTEGER NOT NULL,
                canonical_project_id TEXT NOT NULL,
                canonical_unit_id TEXT,
                listing_price REAL,
                estimated_rent REAL,
                financial_metrics TEXT,
                credibility_score REAL,
                adjusted_score REAL,
                listing_status TEXT,
                agent_identifier TEXT,
                project_name TEXT,
                listing_url TEXT,
                risk_level TEXT,
                risk_reasons TEXT,
                net_worth_monthly REAL,
                revised_investment_score REAL,
                shortlist_eligible TEXT,
                price_semantic_type TEXT,
                price_semantic_status TEXT,
                evidence_level TEXT,
                verification_freshness_status TEXT,
                rent_estimate_eligible TEXT,
                investment_data_eligible TEXT,
                project_rank_eligible TEXT,
                eligibility_reasons TEXT,
                data_quality_version TEXT,
                financial_model_version TEXT,
                PRIMARY KEY (run_id, listing_id)
            );

            CREATE TABLE IF NOT EXISTS project_snapshots (
                run_id TEXT NOT NULL,
                snapshot_date TEXT NOT NULL,
                snapshot_month TEXT NOT NULL,
                canonical_project_id TEXT NOT NULL,
                project_name TEXT,
                median_net_worth_5y REAL,
                median_net_monthly_cash_flow REAL,
                median_net_yield REAL,
                median_coc REAL,
                median_credibility REAL,
                median_stress_cf REAL,
                sale_units INTEGER,
                rental_comps INTEGER,
                agent_count INTEGER,
                suspicious_rate REAL,
                historical_months INTEGER,
                project_rank INTEGER,
                project_investment_score REAL,
                ranking_confidence TEXT,
                metrics_json TEXT,
                segment_key TEXT,
                observation_period TEXT,
                source_snapshot_id TEXT,
                evidence_coverage TEXT,
                data_quality_version TEXT,
                financial_model_version TEXT,
                configuration_hash TEXT,
                qualifying_history_observation INTEGER NOT NULL DEFAULT 0,
                ranking_category TEXT,
                qualification_status TEXT,
                PRIMARY KEY (run_id, canonical_project_id)
            );

            CREATE TABLE IF NOT EXISTS segment_snapshots (
                run_id TEXT NOT NULL,
                snapshot_date TEXT NOT NULL,
                snapshot_month TEXT NOT NULL,
                canonical_project_id TEXT NOT NULL,
                segment_key TEXT NOT NULL,
                project_name TEXT,
                median_net_worth_5y REAL,
                median_net_monthly_cash_flow REAL,
                median_net_yield REAL,
                median_coc REAL,
                median_gross_yield REAL,
                sale_units INTEGER,
                rental_comps INTEGER,
                agent_count INTEGER,
                project_rank INTEGER,
                project_investment_score REAL,
                ranking_confidence TEXT,
                ranking_category TEXT,
                metrics_json TEXT,
                qualifying_history_observation INTEGER NOT NULL DEFAULT 0,
                data_quality_version TEXT,
                financial_model_version TEXT,
                PRIMARY KEY (run_id, canonical_project_id, segment_key)
            );

            CREATE TABLE IF NOT EXISTS listing_units (
                listing_id INTEGER PRIMARY KEY,
                canonical_unit_id TEXT NOT NULL,
                canonical_project_id TEXT NOT NULL,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS unit_registry (
                canonical_unit_id TEXT PRIMARY KEY,
                canonical_project_id TEXT NOT NULL,
                bedrooms INTEGER,
                bathrooms INTEGER,
                area_sqft REAL,
                first_price REAL,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS listing_details (
                listing_id INTEGER PRIMARY KEY,
                canonical_project_id TEXT,
                url TEXT,
                final_url TEXT,
                http_status INTEGER,
                fetched_at TEXT,
                title TEXT,
                headline TEXT,
                description TEXT,
                badges_json TEXT,
                features_json TEXT,
                details_json TEXT,
                agent_json TEXT,
                price_json TEXT,
                content_hash TEXT,
                status TEXT,
                source TEXT,
                payload_json TEXT
            );

            CREATE TABLE IF NOT EXISTS verification_cache (
                cache_key TEXT PRIMARY KEY,
                listing_id INTEGER,
                provider TEXT,
                model TEXT,
                prompt_version TEXT,
                content_hash TEXT,
                response_json TEXT,
                source_urls_json TEXT,
                created_at TEXT,
                used_count INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS web_search_cache (
                cache_key TEXT PRIMARY KEY,
                query TEXT,
                provider TEXT,
                results_json TEXT,
                created_at TEXT
            );
        """)

        conn.execute("CREATE INDEX IF NOT EXISTS idx_snapshot_project "
                     "ON listing_snapshots (canonical_project_id, snapshot_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_snapshot_unit "
                     "ON listing_snapshots (canonical_unit_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_project_snapshot_month "
                     "ON project_snapshots (snapshot_month, canonical_project_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_listing_units_project "
                     "ON listing_units (canonical_project_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_segment_snapshot_month "
                     "ON segment_snapshots (snapshot_month, canonical_project_id)")

        # Idempotent additive migrations for v1 databases.
        migrations = {
            "runs": {
                "run_kind": "TEXT",
                "source_snapshot_id": "TEXT",
                "observation_period": "TEXT",
                "sale_source_watermark": "TEXT",
                "rent_source_watermark": "TEXT",
                "evidence_coverage": "TEXT",
                "data_quality_version": "TEXT",
                "financial_model_version": "TEXT",
                "configuration_hash": "TEXT",
                "qualifying_history_observation": "INTEGER NOT NULL DEFAULT 0",
                "collection_generation": "TEXT",
                "collection_scope": "TEXT",
                "observation_ids_hash": "TEXT",
                "sale_observation_ids_hash": "TEXT",
                "rent_observation_ids_hash": "TEXT",
                "source_data_hash": "TEXT",
                "evidence_completeness": "TEXT",
                "is_new_observation": "INTEGER NOT NULL DEFAULT 0",
            },
            "listing_snapshots": {
                "price_semantic_type": "TEXT",
                "price_semantic_status": "TEXT",
                "evidence_level": "TEXT",
                "verification_freshness_status": "TEXT",
                "rent_estimate_eligible": "TEXT",
                "investment_data_eligible": "TEXT",
                "project_rank_eligible": "TEXT",
                "eligibility_reasons": "TEXT",
                "data_quality_version": "TEXT",
                "financial_model_version": "TEXT",
            },
            "project_snapshots": {
                "segment_key": "TEXT",
                "observation_period": "TEXT",
                "source_snapshot_id": "TEXT",
                "evidence_coverage": "TEXT",
                "data_quality_version": "TEXT",
                "financial_model_version": "TEXT",
                "configuration_hash": "TEXT",
                "qualifying_history_observation": "INTEGER NOT NULL DEFAULT 0",
                "ranking_category": "TEXT",
                "qualification_status": "TEXT",
            },
        }
        for table, columns in migrations.items():
            present = {
                row[1] for row in conn.execute(f"PRAGMA table_info({table})")
            }
            for column, definition in columns.items():
                if column not in present:
                    conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                    )
        if version < SCHEMA_VERSION:
            # Never infer qualification for legacy runs from their old mode
            # and completed flags.  Those runs predate the explicit
            # full-market completion + scope-wide freshness gate; treating
            # every completed non-rescore run as a market observation would
            # promote partial-scope or stale historical snapshots.
            #
            # Only explicitly qualified rows can remain qualifying, and
            # obviously stale/calculation-only rows are demoted defensively.
            conn.execute(
                "UPDATE runs SET qualifying_history_observation = 0 "
                "WHERE qualifying_history_observation = 1 AND ("
                "COALESCE(completed, 0) = 0 OR COALESCE(evidence_coverage, '') "
                "IN ('STALE_SALE_SNAPSHOT', 'STALE_RENT_SNAPSHOT', "
                "'CALCULATION_ONLY', 'PILOT_ONLY', 'TARGETED_SEGMENT_ONLY'))"
            )
            conn.execute(
                "UPDATE project_snapshots SET qualifying_history_observation = "
                "(SELECT qualifying_history_observation FROM runs r "
                 " WHERE r.run_id = project_snapshots.run_id)"
            )
        if version < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    finally:
        conn.close()


def _row_identity(row: Mapping[str, Any]) -> tuple[str, str]:
    project_id = row.get("canonical_project_id") or identity.canonical_project_id(
        row.get("project_name", ""), row.get("state", ""),
    )
    unit_id = row.get("canonical_unit_id") or identity.canonical_unit_id(
        project_id, row.get("bedrooms"), row.get("bathrooms"),
        row.get("area_sqft"), row.get("price"),
        listing_id=row.get("listing_id"), unit_token=row.get("unit_token"),
    )
    return project_id, unit_id


def resolve_units(
    db_path: str, rows: list[dict[str, Any]], snapshot_date: str | None = None,
) -> list[dict[str, Any]]:
    """Attach stable canonical project/unit IDs and persist the mapping.

    A listing already in ``listing_units`` keeps its unit ID even if the asking
    price later changes. New advertisements can still merge through the
    conservative deterministic fingerprint. This avoids treating relisted
    copies of the same unit as independent evidence.
    """
    create_history_schema(db_path)
    seen_at = snapshot_date or snapshot_date_today()
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            for row in rows:
                project_id, default_unit = _row_identity(row)
                listing_id = row.get("listing_id")
                existing = None
                if listing_id is not None:
                    existing = conn.execute(
                        "SELECT canonical_unit_id, canonical_project_id FROM listing_units "
                        "WHERE listing_id = ?", (listing_id,),
                    ).fetchone()
                if existing:
                    unit_id, project_id = existing[0], existing[1]
                    conn.execute(
                        "UPDATE listing_units SET last_seen = ? WHERE listing_id = ?",
                        (seen_at, listing_id),
                    )
                else:
                    unit_id = default_unit
                    if listing_id is not None:
                        conn.execute(
                            """INSERT OR REPLACE INTO listing_units
                               (listing_id, canonical_unit_id, canonical_project_id,
                                first_seen, last_seen)
                               VALUES (?, ?, ?, ?, ?)""",
                            (listing_id, unit_id, project_id, seen_at, seen_at),
                        )
                row["canonical_project_id"] = project_id
                row["canonical_unit_id"] = unit_id

                exists = conn.execute(
                    "SELECT 1 FROM unit_registry WHERE canonical_unit_id = ?",
                    (unit_id,),
                ).fetchone()
                if not exists:
                    conn.execute(
                        """INSERT INTO unit_registry
                           (canonical_unit_id, canonical_project_id, bedrooms, bathrooms,
                            area_sqft, first_price, first_seen, last_seen)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            unit_id, project_id, row.get("bedrooms"),
                            row.get("bathrooms"), row.get("area_sqft"),
                            row.get("price"), seen_at, seen_at,
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE unit_registry SET last_seen = ? WHERE canonical_unit_id = ?",
                        (seen_at, unit_id),
                    )
    finally:
        conn.close()
    return rows


def _financial_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "price", "psf", "area_sqft", "bedrooms", "bathrooms", "monthly_rent",
        "gross_yield_pct", "net_yield_pct", "cash_on_cash_return_pct",
        "net_monthly_cash_flow", "stress_net_monthly_cash_flow", "dscr",
        "stress_dscr", "net_worth_monthly", "annual_rent", "annual_noi",
        "total_acquisition_costs", "total_score", "revised_investment_score",
        "adjusted_score", "credibility_score", "risk_level",
        "price_anomaly_pct", "comparable_price", "shortlist_eligible",
        "default_shortlist_eligible", "rent_basis", "rent_confidence",
        "rent_sample_count",
        "compatible_rent_count", "independent_rent_count",
        "price_semantic_type", "price_semantic_status",
        "evidence_level", "verification_freshness_status",
        "rent_estimate_eligible", "investment_data_eligible",
        "project_rank_eligible", "material_review_required",
        "eligibility_reasons", "expected_collected_rent",
        "raw_price_primary", "raw_price_fallback", "raw_price_display",
        "price_field_path", "parser_version", "source_payload_hash",
        "source_observed_at", "area_unit_status", "bedrooms_raw",
        "bedrooms_status", "transaction_type", "transaction_type_status",
        "proposed_price", "proposed_price_status",
        "price_original", "price_corrected_by_ai",
        "price_correction_status", "price_correction_verified_at",
        "price_correction_evidence_hash",
        "recurring_after_tax_cash_flow", "average_monthly_wealth_creation_5y",
        "cumulative_wealth_creation_5y", "stress_after_tax_cash_flow",
        "data_quality_version", "financial_model_version",
    )
    return {key: row.get(key) for key in keys if row.get(key) is not None}


def save_run(
    db_path: str,
    *,
    run_id: str,
    snapshot_date: str,
    rows: list[dict[str, Any]],
    project_rows: list[dict[str, Any]] | None = None,
    mode: str = "full",
    started_at: str | None = None,
    completed: bool = True,
    notes: str = "",
    segment_rows: list[dict[str, Any]] | None = None,
    source_snapshot_id: str | None = None,
    observation_period: str | None = None,
    sale_source_watermark: str | None = None,
    rent_source_watermark: str | None = None,
    evidence_coverage: str | None = None,
    data_quality_version: str | None = None,
    financial_model_version: str | None = None,
    configuration_hash: str | None = None,
    qualifying_history_observation: bool | None = None,
    run_kind: str | None = None,
    collection_generation: str | None = None,
    collection_scope: str | None = None,
    observation_ids_hash: str | None = None,
    sale_observation_ids_hash: str | None = None,
    rent_observation_ids_hash: str | None = None,
    source_data_hash: str | None = None,
    evidence_completeness: str | None = None,
    is_new_observation: bool | None = None,
) -> None:
    """Append one completed observation run without deleting old snapshots."""
    create_history_schema(db_path)
    snapshot_month = snapshot_date[:7]
    now = utc_now()
    if qualifying_history_observation is None:
        qualifying_history_observation = bool(
            completed and str(mode) in QUALIFYING_OBSERVATION_MODES
        )
    if str(mode) in NON_OBSERVATION_MODES:
        qualifying_history_observation = False
    qualifying_flag = int(bool(qualifying_history_observation))
    if run_kind is None:
        if str(mode) == "PILOT":
            run_kind = "pilot"
        else:
            run_kind = (
                "market_observation" if qualifying_history_observation
                else "calculation_run"
            )
    new_observation_flag = int(
        bool(qualifying_history_observation if is_new_observation is None
             else (is_new_observation and qualifying_history_observation))
    )
    source_snapshot_id = source_snapshot_id or run_id
    observation_period = observation_period or snapshot_month
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                """INSERT OR REPLACE INTO runs
                   (run_id, snapshot_date, snapshot_month, started_at, completed_at,
                    completed, mode, notes, run_kind, source_snapshot_id,
                    observation_period, sale_source_watermark, rent_source_watermark,
                    evidence_coverage, data_quality_version, financial_model_version,
                    configuration_hash, qualifying_history_observation,
                    collection_generation, collection_scope, observation_ids_hash,
                    sale_observation_ids_hash, rent_observation_ids_hash,
                    source_data_hash, evidence_completeness, is_new_observation)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                           ?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, snapshot_date, snapshot_month, started_at or now,
                 now if completed else None, int(completed), mode, notes,
                 run_kind, source_snapshot_id, observation_period,
                 sale_source_watermark, rent_source_watermark, evidence_coverage,
                 data_quality_version, financial_model_version,
                 configuration_hash, qualifying_flag, collection_generation,
                 collection_scope, observation_ids_hash, sale_observation_ids_hash,
                 rent_observation_ids_hash, source_data_hash, evidence_completeness,
                 new_observation_flag),
            )
            for row in rows:
                project_id = row.get("canonical_project_id") or identity.canonical_project_id(
                    row.get("project_name", ""), row.get("state", ""),
                )
                unit_id = row.get("canonical_unit_id")
                if unit_id is None:
                    unit_id = identity.canonical_unit_id(
                        project_id, row.get("bedrooms"), row.get("bathrooms"),
                        row.get("area_sqft"), row.get("price"),
                        listing_id=row.get("listing_id"), unit_token=row.get("unit_token"),
                    )
                conn.execute(
                    """INSERT OR REPLACE INTO listing_snapshots
                       (run_id, snapshot_date, snapshot_month, listing_id,
                        canonical_project_id, canonical_unit_id, listing_price,
                        estimated_rent, financial_metrics, credibility_score,
                        adjusted_score, listing_status, agent_identifier,
                        project_name, listing_url, risk_level, risk_reasons,
                        net_worth_monthly, revised_investment_score, shortlist_eligible,
                        price_semantic_type, price_semantic_status, evidence_level,
                        verification_freshness_status, rent_estimate_eligible,
                        investment_data_eligible, project_rank_eligible,
                        eligibility_reasons, data_quality_version, financial_model_version)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                               ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        run_id, snapshot_date, snapshot_month, row.get("listing_id"),
                        project_id, unit_id, row.get("price"), row.get("monthly_rent"),
                        _json(_financial_payload(row)), row.get("credibility_score"),
                        row.get("adjusted_score"),
                        row.get("listing_status") or row.get("detail_status") or "",
                        row.get("listing_agent") or row.get("agent_identifier") or "Unknown",
                        row.get("project_name"),
                        row.get("url") or row.get("listing_url"),
                        row.get("risk_level"), row.get("risk_reasons"),
                        row.get("net_worth_monthly"),
                        row.get("revised_investment_score"),
                        row.get("default_shortlist_eligible") or row.get("shortlist_eligible"),
                        row.get("price_semantic_type"), row.get("price_semantic_status"),
                        row.get("evidence_level"), row.get("verification_freshness_status"),
                        row.get("rent_estimate_eligible"),
                        row.get("investment_data_eligible"),
                        row.get("project_rank_eligible"),
                        row.get("eligibility_reasons"),
                        row.get("data_quality_version") or data_quality_version,
                        row.get("financial_model_version") or financial_model_version,
                    ),
                )
            for project in project_rows or []:
                conn.execute(
                    """INSERT OR REPLACE INTO project_snapshots
                       (run_id, snapshot_date, snapshot_month, canonical_project_id,
                        project_name, median_net_worth_5y, median_net_monthly_cash_flow,
                        median_net_yield, median_coc, median_credibility,
                        median_stress_cf, sale_units, rental_comps, agent_count,
                        suspicious_rate, historical_months, project_rank,
                        project_investment_score, ranking_confidence, metrics_json,
                        segment_key, observation_period, source_snapshot_id,
                        evidence_coverage, data_quality_version,
                        financial_model_version, configuration_hash,
                        qualifying_history_observation, ranking_category,
                        qualification_status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                               ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        run_id, snapshot_date, snapshot_month,
                        project.get("canonical_project_id"), project.get("project_name"),
                        project.get("Median Monthly Net Worth Improvement (First 5 Years)"),
                        project.get("Median Net Monthly Cash Flow"),
                        project.get("Median Net Yield (%)"),
                        project.get("Median Cash-on-Cash ROI (%)"),
                        project.get("Project Credibility Score"),
                        project.get("Stress Cash Flow"),
                        project.get("Unique Credible Sale Units"),
                        project.get("Unique Rental Comparables"),
                        project.get("Independent Agent Count"),
                        project.get("Suspicious Listing Rate (%)"),
                        project.get("Historical Months Observed"),
                        project.get("Rank") if isinstance(project.get("Rank"), (int, float)) else None,
                        project.get("Project Investment Score"),
                        project.get("Ranking Confidence"),
                        _json(project),
                        project.get("Segment Key") or project.get("_segment_key") or "",
                        observation_period, source_snapshot_id, evidence_coverage,
                        data_quality_version, financial_model_version,
                        configuration_hash, qualifying_flag,
                        project.get("Ranking Category"),
                        project.get("Ranking Status"),
                    ),
                )
            for segment in segment_rows or []:
                conn.execute(
                    """INSERT OR REPLACE INTO segment_snapshots
                       (run_id, snapshot_date, snapshot_month, canonical_project_id,
                        segment_key, project_name, median_net_worth_5y,
                        median_net_monthly_cash_flow, median_net_yield, median_coc,
                        median_gross_yield, sale_units, rental_comps, agent_count,
                        project_rank, project_investment_score, ranking_confidence,
                        ranking_category, metrics_json,
                        qualifying_history_observation, data_quality_version,
                        financial_model_version)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        run_id, snapshot_date, snapshot_month,
                        segment.get("canonical_project_id"),
                        segment.get("Segment Key") or segment.get("_segment_key") or "",
                        segment.get("Project Name"),
                        segment.get("Median Monthly Net Worth Improvement (First 5 Years)"),
                        segment.get("Median Net Monthly Cash Flow"),
                        segment.get("Median Net Yield (%)"),
                        segment.get("Median Cash-on-Cash ROI (%)"),
                        segment.get("Median Gross Yield (%)"),
                        segment.get("Unique Credible Sale Units"),
                        segment.get("Unique Rental Comparables"),
                        segment.get("Independent Agent Count"),
                        segment.get("Rank") if isinstance(segment.get("Rank"), int) else None,
                        segment.get("Project Investment Score"),
                        segment.get("Ranking Confidence"),
                        segment.get("Ranking Category"),
                        _json(segment), qualifying_flag, data_quality_version,
                        financial_model_version,
                    ),
                )
    finally:
        conn.close()


def latest_completed_runs_by_month(
    db_path: str, *, qualifying_only: bool = False,
) -> list[dict[str, Any]]:
    """One latest completed run per calendar month (never per repeat run)."""
    create_history_schema(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        qualifying_clause = (
            " AND qualifying_history_observation = 1" if qualifying_only else ""
        )
        rows = conn.execute(
            f"""SELECT run_id, snapshot_date, snapshot_month, completed_at
               FROM (
                 SELECT run_id, snapshot_date, snapshot_month, completed_at,
                        ROW_NUMBER() OVER (
                          PARTITION BY snapshot_month
                          ORDER BY completed_at DESC, run_id DESC
                        ) AS rn
                 FROM runs WHERE completed = 1{qualifying_clause}
               ) WHERE rn = 1
               ORDER BY snapshot_month"""
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def latest_completed_run(db_path: str) -> dict[str, Any] | None:
    runs = latest_completed_runs_by_month(db_path)
    return runs[-1] if runs else None


def latest_observation_run(
    db_path: str, *, qualifying_only: bool = True,
) -> dict[str, Any] | None:
    """Return the most recent completed run with observation identity fields."""
    create_history_schema(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        clause = (
            " AND qualifying_history_observation = 1" if qualifying_only else ""
        )
        row = conn.execute(
            f"""SELECT * FROM runs
                WHERE completed = 1{clause}
                ORDER BY completed_at DESC, run_id DESC LIMIT 1"""
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def project_history(
    db_path: str, *, snapshot_months: Iterable[str] | None = None,
    qualifying_only: bool = True,
) -> list[dict[str, Any]]:
    """Return project metrics for the chosen latest-completed run/month."""
    create_history_schema(db_path)
    months = set(snapshot_months) if snapshot_months is not None else None
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        qualifying_clause = (
            " AND qualifying_history_observation = 1" if qualifying_only else ""
        )
        rows = conn.execute(
            f"""SELECT p.* FROM project_snapshots p
               WHERE p.run_id IN (
                 SELECT run_id FROM (
                   SELECT run_id, snapshot_month,
                          ROW_NUMBER() OVER (
                            PARTITION BY snapshot_month
                            ORDER BY completed_at DESC, run_id DESC
                          ) AS rn
                   FROM runs WHERE completed = 1{qualifying_clause}
                 ) WHERE rn = 1
               ) ORDER BY p.snapshot_month, p.project_name"""
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows if months is None or row["snapshot_month"] in months]


def segment_history(
    db_path: str, *, snapshot_months: Iterable[str] | None = None,
    qualifying_only: bool = True,
) -> list[dict[str, Any]]:
    """Return segment snapshots for qualifying monthly observations."""
    create_history_schema(db_path)
    months = set(snapshot_months) if snapshot_months is not None else None
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        qualifying_clause = (
            " AND qualifying_history_observation = 1" if qualifying_only else ""
        )
        rows = conn.execute(
            f"""SELECT s.* FROM segment_snapshots s
                WHERE s.run_id IN (
                  SELECT run_id FROM (
                    SELECT run_id, snapshot_month,
                           ROW_NUMBER() OVER (
                             PARTITION BY snapshot_month
                             ORDER BY completed_at DESC, run_id DESC
                           ) AS rn
                    FROM runs WHERE completed = 1{qualifying_clause}
                  ) WHERE rn = 1
                ) ORDER BY s.snapshot_month, s.canonical_project_id, s.segment_key"""
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows if months is None or row["snapshot_month"] in months]


def cached_detail(
    db_path: str, listing_id: Any, ttl_days: int = 30, *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM listing_details WHERE listing_id = ?", (listing_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    finally:
        conn.close()
    if not row:
        return None
    fetched = _parse_time(row["fetched_at"])
    if not fetched:
        return None
    current = now or datetime.now(timezone.utc)
    if current - fetched > timedelta(days=ttl_days):
        return None
    payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
    payload.setdefault("fetched_at", row["fetched_at"])
    payload.setdefault("status", row["status"])
    return payload


def upsert_detail(db_path: str, detail: Mapping[str, Any]) -> None:
    create_history_schema(db_path)
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                """INSERT OR REPLACE INTO listing_details
                   (listing_id, canonical_project_id, url, final_url, http_status,
                    fetched_at, title, headline, description, badges_json,
                    features_json, details_json, agent_json, price_json,
                    content_hash, status, source, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    detail.get("listing_id"), detail.get("canonical_project_id"),
                    detail.get("url"), detail.get("final_url"), detail.get("http_status"),
                    detail.get("fetched_at"), detail.get("title"), detail.get("headline"),
                    detail.get("description"), _json(detail.get("badges") or []),
                    _json(detail.get("features") or []), detail.get("details_json"),
                    _json(detail.get("agent") or {}), _json(detail.get("price_data") or {}),
                    detail.get("content_hash"), detail.get("status"),
                    detail.get("source", "PropertyGuru detail page"), _json(detail),
                ),
            )
    finally:
        conn.close()


def get_ai_cache(db_path: str, cache_key: str) -> dict[str, Any] | None:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM verification_cache WHERE cache_key = ?", (cache_key,),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    finally:
        conn.close()
    if not row:
        return None
    response = json.loads(row["response_json"]) if row["response_json"] else None
    if not response:
        return None
    response["_cache"] = {
        "created_at": row["created_at"],
        "provider": row["provider"],
        "model": row["model"],
        "used_count": row["used_count"],
    }
    return response


def get_ai_cache_by_content(
    db_path: str, *, listing_id: Any, content_hash: str | None,
    provider: str, model: str, prompt_version: str,
) -> dict[str, Any] | None:
    """Fallback cache lookup that ignores volatile prompt timestamps.

    The detail-page content hash plus listing ID/model/version identifies the
    reviewed market evidence. This keeps repeat runs from paying for the same
    review when only run timestamps changed.
    """
    if not content_hash:
        return None
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """SELECT * FROM verification_cache
               WHERE listing_id = ? AND content_hash = ? AND provider = ?
                 AND model = ? AND prompt_version = ?
               ORDER BY created_at ASC, rowid ASC LIMIT 1""",
            (listing_id, content_hash, provider, model, prompt_version),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    finally:
        conn.close()
    if not row:
        return None
    response = json.loads(row["response_json"]) if row["response_json"] else None
    if not response:
        return None
    response["_cache"] = {
        "created_at": row["created_at"], "provider": row["provider"],
        "model": row["model"], "used_count": row["used_count"],
    }
    return response


def get_ai_cache_by_listing(
    db_path: str, *, listing_id: Any, provider: str, model: str,
    prompt_version: str,
) -> dict[str, Any] | None:
    """Fallback for candidates without a fetched detail-page content hash."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """SELECT * FROM verification_cache
               WHERE listing_id = ? AND provider = ? AND model = ?
                 AND prompt_version = ?
               ORDER BY created_at ASC, rowid ASC LIMIT 1""",
            (listing_id, provider, model, prompt_version),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    finally:
        conn.close()
    if not row:
        return None
    response = json.loads(row["response_json"]) if row["response_json"] else None
    if not response:
        return None
    response["_cache"] = {
        "created_at": row["created_at"], "provider": row["provider"],
        "model": row["model"], "used_count": row["used_count"],
    }
    return response


def put_ai_cache(
    db_path: str, cache_key: str, *, listing_id: Any, provider: str,
    model: str, prompt_version: str, content_hash: str,
    response: Mapping[str, Any], source_urls: list[str], created_at: str | None = None,
) -> None:
    create_history_schema(db_path)
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                """INSERT INTO verification_cache
                   (cache_key, listing_id, provider, model, prompt_version,
                    content_hash, response_json, source_urls_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(cache_key) DO UPDATE SET
                    response_json=excluded.response_json,
                    source_urls_json=excluded.source_urls_json,
                    created_at=excluded.created_at,
                    used_count=verification_cache.used_count + 1""",
                (
                    cache_key, listing_id, provider, model, prompt_version, content_hash,
                    _json(response), _json(source_urls), created_at or utc_now(),
                ),
            )
    finally:
        conn.close()


def cache_web_search(db_path: str, cache_key: str, query: str, provider: str,
                     results: list[dict[str, Any]]) -> None:
    create_history_schema(db_path)
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                """INSERT OR REPLACE INTO web_search_cache
                   (cache_key, query, provider, results_json, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (cache_key, query, provider, _json(results), utc_now()),
            )
    finally:
        conn.close()


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


__all__ = [
    "SCHEMA_VERSION",
    "utc_now",
    "snapshot_date_today",
    "new_run_id",
    "create_history_schema",
    "resolve_units",
    "save_run",
    "latest_completed_runs_by_month",
    "latest_completed_run",
    "project_history",
    "segment_history",
    "cached_detail",
    "upsert_detail",
    "get_ai_cache",
    "get_ai_cache_by_content",
    "get_ai_cache_by_listing",
    "put_ai_cache",
    "cache_web_search",
]
