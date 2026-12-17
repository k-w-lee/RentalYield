#!/usr/bin/env python3
"""Main orchestrator for the PropertyGuru rental-yield shortlist.

Pipeline
--------
A. Discover current district codes live.
B. Scrape sale listings per KL/Selangor area (correct district or keyword URL).
C. Refresh rent listings project-by-project and cache valid medians.
D. Join comparable rents, calculate cash flow/yield, score and rank.
E. Write scored, unscored, rent-trace and area-progress CSVs.

Usage (from backend/):
    python3 scraper.py                      # full scrape + rents + score
    python3 scraper.py --resume             # resume completed/incomplete areas
    python3 scraper.py --skip-sale --refresh-rent
    python3 scraper.py --rescore-only       # recalc with current assumptions
"""

from __future__ import annotations

import argparse
import copy
import csv
import json
import logging
import math
import re
import shutil
import sqlite3
import statistics
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

import cloudscraper
import yaml
from tqdm import tqdm

import analysis_columns as analysis
import config_validation
import discover_districts as dd
import env_utils
import evidence as evidence_mod
import evidence_recovery
import excel_export
import history as history_mod
import identity
import loan as loan_mod
import pg_common as pgb
import price_semantics as price_sem
import project_ranking
import portal_access
import rent_proxy as rp
import research_queue
import score as score_mod
import segments
import targeted_collection
import v3_pipeline

log = logging.getLogger(__name__)


class RequestBudgetExceeded(RuntimeError):
    """Raised when the configured per-run HTTP request budget is exhausted."""


class RequestBudget:
    """Strict run-scoped request budget shared by every collection phase."""

    def __init__(self, max_requests: int):
        self.max_requests = max(0, int(max_requests))
        self.requests = 0
        self.successes = 0

    @property
    def remaining(self) -> int:
        return max(0, self.max_requests - self.requests)

    @property
    def exhausted(self) -> bool:
        return self.requests >= self.max_requests

    def consume(self) -> bool:
        if self.requests >= self.max_requests:
            return False
        self.requests += 1
        return True


class BudgetedScraper:
    """HTTP session proxy that enforces a strict shared request budget."""

    def __init__(self, inner: Any, budget: RequestBudget):
        self._inner = inner
        self.budget = budget
        self.headers = getattr(inner, "headers", {})

    def get(self, *args: Any, **kwargs: Any):
        if not self.budget.consume():
            raise RequestBudgetExceeded("configured request budget exhausted")
        response = self._inner.get(*args, **kwargs)
        # A response that was returned is not a successful collection
        # outcome: HTTP 403/429 responses consume budget too and must not be
        # reported as successes in request-phase accounting.
        status = getattr(response, "status_code", 0)
        try:
            if 200 <= int(status) < 400:
                self.budget.successes += 1
        except (TypeError, ValueError):
            pass
        return response

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

# ── Paths ──────────────────────────────────────────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = PROJECT_ROOT / "backend"
CITIES_FILE = BACKEND_DIR / "cities.json"
CONFIG_FILE = BACKEND_DIR / "config.yaml"
STATE_DB = PROJECT_ROOT / "scrape_state.db"
RENT_CACHE_DB = PROJECT_ROOT / "rent_cache.db"
OUTPUT_DIR = PROJECT_ROOT / "output"
ALL_SALES_CSV = OUTPUT_DIR / "all_sales_listings.csv"
UNSCORED_SALES_CSV = OUTPUT_DIR / "unscored_sales_listings.csv"
ALL_RENTALS_CSV = OUTPUT_DIR / "all_rentals_listings.csv"
SHORTLIST_CSV = OUTPUT_DIR / "top_shortlist.csv"
BEST_PROJECTS_CSV = OUTPUT_DIR / "best_project_ranking.csv"
PROJECT_SEGMENTS_CSV = OUTPUT_DIR / "project_segment_ranking.csv"
OPPORTUNITY_WATCHLIST_CSV = OUTPUT_DIR / "opportunity_watchlist.csv"
MARKET_REFERENCE_CSV = OUTPUT_DIR / "market_reference_comparables.csv"
DATA_INTEGRITY_AUDIT_CSV = OUTPUT_DIR / "data_integrity_audit.csv"
RENTAL_MATCH_AUDIT_CSV = OUTPUT_DIR / "rental_match_audit.csv"
SUSPICIOUS_CSV = OUTPUT_DIR / "suspicious_listings.csv"
PROJECT_HISTORY_CSV = OUTPUT_DIR / "project_history.csv"
VERIFICATION_AUDIT_CSV = OUTPUT_DIR / "verification_audit.csv"
WORKBOOK_PATH = OUTPUT_DIR / "rental_yield_v3.xlsx"
AREA_PROGRESS_CSV = OUTPUT_DIR / "area_progress.csv"
RUN_METADATA_JSON = OUTPUT_DIR / "run_metadata.json"

MIN_SALE_AREA_SQFT = 100.0
MAX_SALE_AREA_SQFT = 20_000.0
MIN_SALE_PRICE = 10_000.0
MAX_SALE_PRICE = 10_000_000.0
ALLOWED_REGIONS = {"kualalumpur", "selangor"}
SCRAPE_SCHEMA_VERSION = 2
PARSER_VERSION = price_sem.PARSER_VERSION


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _search_param_hash(url: str) -> str:
    """Hash search parameters excluding the page number."""
    try:
        parsed = urlparse(url)
        from urllib.parse import parse_qsl, urlencode
        params = [
            (key, value) for key, value in parse_qsl(parsed.query)
            if key != "page"
        ]
        canonical = f"{parsed.path}?{urlencode(sorted(params))}"
    except Exception:
        canonical = str(url)
    return __import__("hashlib").sha1(canonical.encode("utf-8")).hexdigest()[:16]


def _age_days(value: str | None) -> int | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max((datetime.now(timezone.utc) - parsed).days, 0)


# ── Config / inputs ─────────────────────────────────────────────────────────

def load_config() -> dict:
    """Load and validate config.yaml."""
    with open(CONFIG_FILE, encoding="utf-8") as handle:
        config = yaml.safe_load(handle) or {}
    config_validation.validate_config(config)
    weights = config.get("scoring", {}).get("weights", {})
    score_mod.validate_weights(weights)
    score_mod.validate_investment_weights(
        config.get("ranking", {}).get("weights", {}),
    )
    for section in ("scraper", "loan", "costs", "scoring"):
        if not isinstance(config.get(section), dict):
            raise ValueError(f"config.yaml missing section: {section}")
    return config


def load_cities() -> dict[str, list[str]]:
    with open(CITIES_FILE, encoding="utf-8") as handle:
        return json.load(handle)


# ── State DB schema ─────────────────────────────────────────────────────────

def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def create_state_schema(db_path: str) -> None:
    """Create/migrate scrape_state.db.

    The original scrape_state primary key was (area_name, listing_type). Seven
    names exist in both KL and Selangor, so those rows collided and one state's
    progress could skip the other. The new key includes state.
    """
    backup_path = None
    pg = Path(db_path)
    if pg.exists() and pg.stat().st_size > 0:
        try:
            probe = sqlite3.connect(db_path)
            try:
                tables = {
                    row[0] for row in probe.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                sale_columns = {
                    row[1] for row in probe.execute("PRAGMA table_info(sale_listings)")
                }
            finally:
                probe.close()
            if "sale_listings" in tables and "raw_price_primary" not in sale_columns:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                backup_path = pg.with_name(
                    f"{pg.stem}.v1-backup-{stamp}{pg.suffix}"
                )
                shutil.copy2(pg, backup_path)
                log.warning(
                    "Backed up legacy scrape state to %s before v3.1 migration.",
                    backup_path,
                )
        except sqlite3.Error:
            backup_path = None
    conn = sqlite3.connect(db_path)
    try:
        old_state = None
        if _table_exists(conn, "scrape_state"):
            columns = _table_columns(conn, "scrape_state")
            if "state" not in columns:
                old_state = "scrape_state_legacy"
                conn.execute("ALTER TABLE scrape_state RENAME TO scrape_state_legacy")

        conn.executescript("""
            CREATE TABLE IF NOT EXISTS scrape_state (
                state TEXT NOT NULL DEFAULT '',
                area_name TEXT NOT NULL,
                listing_type TEXT NOT NULL DEFAULT 'sale',
                completed INTEGER NOT NULL DEFAULT 0,
                last_page INTEGER NOT NULL DEFAULT 0,
                total_pages INTEGER NOT NULL DEFAULT 0,
                scraped_at TEXT,
                coverage_status TEXT DEFAULT '',
                search_param_hash TEXT DEFAULT '',
                expected_pages INTEGER DEFAULT 0,
                pages_fetched INTEGER DEFAULT 0,
                reported_result_count INTEGER DEFAULT 0,
                parsed_count INTEGER DEFAULT 0,
                rejected_count_json TEXT DEFAULT '{}',
                observation_at TEXT,
                collection_generation TEXT DEFAULT '',
                parser_version TEXT DEFAULT '',
                schema_version INTEGER DEFAULT 0,
                search_params_json TEXT DEFAULT '',
                PRIMARY KEY (state, area_name, listing_type)
            );

            CREATE TABLE IF NOT EXISTS collection_generations (
                generation_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                scope TEXT DEFAULT '',
                purpose TEXT DEFAULT '',
                completed INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS sale_listings (
                listing_id INTEGER PRIMARY KEY,
                listing_url TEXT,
                project_name TEXT NOT NULL,
                price REAL,
                area_sqft REAL,
                bedrooms INTEGER,
                bathrooms INTEGER,
                address TEXT,
                state TEXT,
                area_name TEXT,
                district_code TEXT,
                build_year INTEGER,
                property_type TEXT,
                tenure TEXT,
                listing_agent TEXT,
                listing_region TEXT,
                listing_district TEXT,
                listing_meta_json TEXT,
                scraped_at TEXT,
                raw_price_primary TEXT,
                raw_price_fallback TEXT,
                raw_price_display TEXT,
                price_field_path TEXT,
                currency TEXT,
                payment_frequency TEXT,
                price_qualifier TEXT,
                price_semantic_type TEXT,
                price_semantic_status TEXT,
                parser_version TEXT,
                source_payload_hash TEXT,
                source_observed_at TEXT,
                area_source_value REAL,
                area_source_unit TEXT,
                area_unit_status TEXT,
                bedrooms_raw TEXT,
                bedrooms_status TEXT,
                layout_type TEXT,
                transaction_type TEXT,
                transaction_type_status TEXT,
                source_project_id TEXT,
                canonical_project_id TEXT,
                project_identity_status TEXT,
                search_purpose TEXT,
                price_original REAL,
                price_corrected_by_ai TEXT,
                price_correction_status TEXT,
                price_correction_reason TEXT,
                price_correction_verified_at TEXT,
                price_correction_evidence_hash TEXT
            );

            CREATE TABLE IF NOT EXISTS sale_rejected_listings (
                listing_id INTEGER,
                listing_url TEXT,
                state TEXT,
                area_name TEXT,
                rejection_reason TEXT,
                scraped_at TEXT,
                source_payload_hash TEXT,
                raw_payload_json TEXT,
                PRIMARY KEY (listing_id, rejection_reason, scraped_at)
            );

            CREATE TABLE IF NOT EXISTS sale_reference_listings (
                listing_id INTEGER PRIMARY KEY,
                listing_url TEXT,
                project_name TEXT NOT NULL,
                price REAL,
                area_sqft REAL,
                bedrooms INTEGER,
                bathrooms INTEGER,
                address TEXT,
                state TEXT,
                area_name TEXT,
                district_code TEXT,
                build_year INTEGER,
                property_type TEXT,
                tenure TEXT,
                listing_agent TEXT,
                listing_region TEXT,
                listing_district TEXT,
                listing_meta_json TEXT,
                scraped_at TEXT,
                raw_price_primary TEXT,
                raw_price_fallback TEXT,
                raw_price_display TEXT,
                price_field_path TEXT,
                currency TEXT,
                payment_frequency TEXT,
                price_qualifier TEXT,
                price_semantic_type TEXT,
                price_semantic_status TEXT,
                parser_version TEXT,
                source_payload_hash TEXT,
                source_observed_at TEXT,
                area_source_value REAL,
                area_source_unit TEXT,
                area_unit_status TEXT,
                bedrooms_raw TEXT,
                bedrooms_status TEXT,
                layout_type TEXT,
                transaction_type TEXT,
                transaction_type_status TEXT,
                source_project_id TEXT,
                canonical_project_id TEXT,
                project_identity_status TEXT,
                search_purpose TEXT,
                price_original REAL,
                price_corrected_by_ai TEXT,
                price_correction_status TEXT,
                price_correction_reason TEXT,
                price_correction_verified_at TEXT,
                price_correction_evidence_hash TEXT
            );
        """)

        for column, definition in (
            ("listing_region", "TEXT"), ("listing_district", "TEXT"),
            ("listing_meta_json", "TEXT"),
        ):
            if column not in _table_columns(conn, "sale_listings"):
                conn.execute(f"ALTER TABLE sale_listings ADD COLUMN {column} {definition}")

        sale_migrations = {
            "raw_price_primary": "TEXT", "raw_price_fallback": "TEXT",
            "raw_price_display": "TEXT", "price_field_path": "TEXT",
            "currency": "TEXT", "payment_frequency": "TEXT",
            "price_qualifier": "TEXT", "price_semantic_type": "TEXT",
            "price_semantic_status": "TEXT", "parser_version": "TEXT",
            "source_payload_hash": "TEXT", "source_observed_at": "TEXT",
            "area_source_value": "REAL", "area_source_unit": "TEXT",
            "area_unit_status": "TEXT", "bedrooms_raw": "TEXT",
            "bedrooms_status": "TEXT", "layout_type": "TEXT",
            "transaction_type": "TEXT", "transaction_type_status": "TEXT",
            "source_project_id": "TEXT", "canonical_project_id": "TEXT",
            "project_identity_status": "TEXT", "search_purpose": "TEXT",
            "price_original": "REAL",
            "price_corrected_by_ai": "TEXT",
            "price_correction_status": "TEXT",
            "price_correction_reason": "TEXT",
            "price_correction_verified_at": "TEXT",
            "price_correction_evidence_hash": "TEXT",
        }
        for column, definition in sale_migrations.items():
            if column not in _table_columns(conn, "sale_listings"):
                conn.execute(f"ALTER TABLE sale_listings ADD COLUMN {column} {definition}")
            # The separate reference table shares the listing-row upsert
            # columns.  v3.1.2 production created it before the price
            # correction columns existed and never wrote a reference row, so
            # the missing-column error only appeared at first real use.
            if column not in _table_columns(conn, "sale_reference_listings"):
                conn.execute(
                    f"ALTER TABLE sale_reference_listings ADD COLUMN {column} {definition}"
                )

        state_migrations = {
            "coverage_status": "TEXT DEFAULT ''",
            "search_param_hash": "TEXT DEFAULT ''",
            "expected_pages": "INTEGER DEFAULT 0",
            "pages_fetched": "INTEGER DEFAULT 0",
            "reported_result_count": "INTEGER DEFAULT 0",
            "parsed_count": "INTEGER DEFAULT 0",
            "rejected_count_json": "TEXT DEFAULT '{}'",
            "observation_at": "TEXT",
            "collection_generation": "TEXT DEFAULT ''",
            "parser_version": "TEXT DEFAULT ''",
            "schema_version": "INTEGER DEFAULT 0",
            "search_params_json": "TEXT DEFAULT ''",
        }
        for column, definition in state_migrations.items():
            if column not in _table_columns(conn, "scrape_state"):
                conn.execute(f"ALTER TABLE scrape_state ADD COLUMN {column} {definition}")

        generation_migrations = {
            "outcome": "TEXT DEFAULT ''",
            "outcome_detail_json": "TEXT DEFAULT '{}'",
            "completed_at": "TEXT DEFAULT ''",
        }
        for column, definition in generation_migrations.items():
            if column not in _table_columns(conn, "collection_generations"):
                conn.execute(
                    f"ALTER TABLE collection_generations ADD COLUMN {column} {definition}"
                )

        if old_state:
            old_rows = conn.execute(
                f"SELECT area_name, listing_type, completed, last_page, total_pages, "
                f"scraped_at FROM {old_state}"
            ).fetchall()
            for area_name, listing_type, completed, last_page, total_pages, scraped_at in old_rows:
                inferred = conn.execute(
                    "SELECT state FROM sale_listings WHERE area_name = ? "
                    "GROUP BY state ORDER BY COUNT(*) DESC LIMIT 1",
                    (area_name,),
                ).fetchone()
                state = inferred[0] if inferred and inferred[0] else ""
                conn.execute(
                    """INSERT OR IGNORE INTO scrape_state
                       (state, area_name, listing_type, completed, last_page,
                        total_pages, scraped_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (state, area_name, listing_type, completed, last_page, total_pages, scraped_at),
                )
            conn.execute(f"DROP TABLE {old_state}")
            log.warning(
                "Migrated scrape_state to state-qualified keys (%s legacy rows).",
                len(old_rows),
            )

        conn.executescript("""
            CREATE INDEX IF NOT EXISTS idx_sale_project ON sale_listings (project_name);
            CREATE INDEX IF NOT EXISTS idx_sale_area ON sale_listings (area_name, state);
            CREATE INDEX IF NOT EXISTS idx_sale_canonical ON sale_listings (canonical_project_id);
            CREATE INDEX IF NOT EXISTS idx_reference_canonical
                ON sale_reference_listings (canonical_project_id);
        """)
        conn.commit()
    finally:
        conn.close()


def get_scrape_state(
    db_path: str, state: str, area_name: str, listing_type: str = "sale"
) -> dict | None:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT completed, last_page, total_pages, scraped_at, coverage_status, "
            "search_param_hash, expected_pages, pages_fetched, reported_result_count, "
            "parsed_count, rejected_count_json, observation_at, "
            "collection_generation, parser_version, schema_version, "
            "search_params_json FROM scrape_state "
            "WHERE state = ? AND area_name = ? AND listing_type = ?",
            (state, area_name, listing_type),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return {
        "completed": bool(row[0]),
        "last_page": row[1],
        "total_pages": row[2],
        "scraped_at": row[3],
        "coverage_status": row[4] or "",
        "search_param_hash": row[5] or "",
        "expected_pages": row[6] or 0,
        "pages_fetched": row[7] or 0,
        "reported_result_count": row[8] or 0,
        "parsed_count": row[9] or 0,
        "rejected_count_json": row[10] or "{}",
        "observation_at": row[11] or "",
        "collection_generation": row[12] or "",
        "parser_version": row[13] or "",
        "schema_version": row[14] or 0,
        "search_params_json": row[15] or "",
    }


def upsert_scrape_state(
    db_path: str, state: str, area_name: str, listing_type: str,
    completed: bool, last_page: int, total_pages: int,
    *,
    coverage_status: str = "",
    search_param_hash: str = "",
    expected_pages: int = 0,
    pages_fetched: int = 0,
    reported_result_count: int = 0,
    parsed_count: int = 0,
    rejected_counts: Mapping[str, int] | None = None,
    observation_at: str | None = None,
    collection_generation: str = "",
    parser_version: str = "",
    schema_version: int = 0,
    search_params_json: str = "",
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                """INSERT OR REPLACE INTO scrape_state
                   (state, area_name, listing_type, completed, last_page,
                    total_pages, scraped_at, coverage_status, search_param_hash,
                   expected_pages, pages_fetched, reported_result_count,
                   parsed_count, rejected_count_json, observation_at,
                   collection_generation, parser_version, schema_version,
                   search_params_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (state, area_name, listing_type, int(completed), last_page,
                 total_pages, utc_now_iso(), coverage_status, search_param_hash,
                 expected_pages, pages_fetched, reported_result_count,
                 parsed_count,
                 json.dumps(dict(rejected_counts or {}), sort_keys=True),
                 observation_at or utc_now_iso(),
                 collection_generation, parser_version, int(schema_version),
                 search_params_json),
            )
    finally:
        conn.close()


def new_collection_generation(scope: str, purpose: str) -> str:
    return (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-" + purpose + "-" + __import__("uuid").uuid4().hex[:8]
    )


def register_collection_generation(
    db_path: str, generation_id: str, scope: str, purpose: str,
) -> str:
    """Register a stable generation and return its start watermark.

    The watermark is reused across interruption/resume invocations so a purge
    cutoff never moves forward and deletes observations collected earlier in
    the same refresh generation.
    """
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            existing = conn.execute(
                "SELECT started_at FROM collection_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
            if existing:
                return str(existing[0])
            started_at = utc_now_iso()
            conn.execute(
                "INSERT INTO collection_generations "
                "(generation_id, started_at, scope, purpose, completed) "
                "VALUES (?, ?, ?, ?, 0)",
                (generation_id, started_at, scope, purpose),
            )
            return started_at
    finally:
        conn.close()


GENERATION_OUTCOMES = (
    "COMPLETE", "PARTIAL", "CAPPED", "FAILED", "BUDGET_EXHAUSTED",
    "ACCESS_RESTRICTED",
)


def latest_collection_generation(
    db_path: str, purpose: str,
) -> dict[str, Any] | None:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT generation_id, started_at, scope, completed, outcome "
            "FROM collection_generations WHERE purpose = ? "
            "ORDER BY started_at DESC LIMIT 1",
            (purpose,),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    finally:
        conn.close()
    if not row:
        return None
    return {
        "generation_id": row[0], "started_at": row[1],
        "scope": row[2] or "", "completed": bool(row[3]),
        "outcome": row[4] or "",
    }


def mark_collection_generation_complete(
    db_path: str, generation_id: str, completed: bool = True,
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                "UPDATE collection_generations SET completed = ? "
                "WHERE generation_id = ?",
                (int(completed), generation_id),
            )
    finally:
        conn.close()


def collection_generation_outcome(
    db_path: str, generation_id: str, listing_type: str,
    expected_targets: Any = None, *,
    access_restricted: bool = False,
    budget_exhausted: bool = False,
) -> dict[str, Any]:
    """Classify one collection generation from its actual target outcomes.

    A generation is COMPLETE only when every target in the planned collection
    scope has a terminal successful coverage row for this exact generation.
    A run-level access denial or exhausted request budget is never reported as
    completion.  The old ``not candidates`` test looked successful only by
    accident because the processed list had been filtered in place.
    """
    expected = {
        (str(state or "").strip(), str(area or "").strip())
        for state, area in (expected_targets or [])
    }
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(row) for row in conn.execute(
                "SELECT state, area_name, coverage_status, completed, "
                "parsed_count FROM scrape_state "
                "WHERE listing_type = ? AND collection_generation = ?",
                (listing_type, generation_id),
            )]
        finally:
            conn.close()
    except sqlite3.Error:
        rows = []
    by_target = {
        (str(row.get("state") or "").strip(), str(row.get("area_name") or "").strip()): row
        for row in rows
    }
    missing = sorted(expected - set(by_target)) if expected else []
    statuses = [
        str(by_target[key].get("coverage_status") or "").upper()
        for key in sorted(expected) if key in by_target
    ] if expected else [
        str(row.get("coverage_status") or "").upper() for row in rows
    ]
    success = {"COMPLETE", "CONFIRMED_ZERO_RESULT"}
    counts = {
        "expected_targets": len(expected),
        "observed_targets": len(by_target),
        "missing_targets": len(missing),
        "complete_targets": sum(1 for value in statuses if value in success),
        "capped_targets": sum(1 for value in statuses if value == "CAPPED"),
        "failed_targets": sum(1 for value in statuses if value == "FAILED"),
        "in_progress_targets": sum(
            1 for value in statuses if value in {"", "IN_PROGRESS", "PARTIAL"}
        ),
    }
    if access_restricted:
        outcome = "ACCESS_RESTRICTED"
    elif expected and not missing and statuses and all(
        value in success for value in statuses
    ):
        outcome = "COMPLETE"
    elif budget_exhausted:
        outcome = "BUDGET_EXHAUSTED"
    elif not expected or missing:
        outcome = "PARTIAL"
    elif counts["failed_targets"]:
        outcome = "FAILED"
    elif counts["capped_targets"]:
        outcome = "CAPPED"
    elif counts["in_progress_targets"]:
        outcome = "PARTIAL"
    else:
        # An unrecognised coverage status can never prove exhaustive
        # collection.  COMPLETE is only returned by the all-success branch
        # above.
        outcome = "PARTIAL"
    return {
        "outcome": outcome,
        "counts": counts,
        "missing_targets": [
            f"{state}::{area}" for state, area in missing
        ],
        "expected_targets": len(expected),
        "listing_type": listing_type,
        "generation_id": generation_id,
    }


def record_collection_generation_outcome(
    db_path: str, generation_id: str, outcome: str,
    detail: Mapping[str, Any] | None = None,
) -> None:
    """Persist an explicit outcome; only COMPLETE marks the generation done."""
    outcome = str(outcome or "").upper()
    if outcome not in GENERATION_OUTCOMES:
        raise ValueError(f"unknown collection generation outcome: {outcome}")
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                "UPDATE collection_generations SET completed = ?, outcome = ?, "
                "outcome_detail_json = ?, completed_at = ? "
                "WHERE generation_id = ?",
                (
                    1 if outcome == "COMPLETE" else 0, outcome,
                    json.dumps(dict(detail or {}), sort_keys=True, default=str),
                    utc_now_iso() if outcome == "COMPLETE" else "",
                    generation_id,
                ),
            )
    finally:
        conn.close()


def resume_state_compatible(
    state_info: Mapping[str, Any] | None, expected_hash: str,
    *, purpose: str, parser_version: str = PARSER_VERSION,
    schema_version: int = SCRAPE_SCHEMA_VERSION,
) -> bool:
    """True only when a stored state is a compatible v3.1.1 observation."""
    if not state_info:
        return False
    if str(state_info.get("search_param_hash") or "") != expected_hash:
        return False
    if str(state_info.get("parser_version") or "") != str(parser_version):
        return False
    if int(state_info.get("schema_version") or 0) != int(schema_version):
        return False
    if not str(state_info.get("collection_generation") or ""):
        return False
    return True


def _num(value: Any) -> float | None:
    try:
        if value in (None, ""):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int | None:
    try:
        if value in (None, ""):
            return None
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _bedroom_count(value: Any) -> int | None:
    """Normalise legacy -1 'unknown' values to None; studios (0) are valid."""
    bedrooms = _int(value)
    if bedrooms is None or bedrooms < 0:
        return None
    return bedrooms


def upsert_sale_listings(
    db_path: str, listings: list[dict], scraped_at: str | None = None
) -> None:
    if not listings:
        return
    when = scraped_at or utc_now_iso()
    _upsert_listing_table("sale_listings", db_path, listings, when)


SALE_LISTING_COLUMNS = [
    "listing_id", "listing_url", "project_name", "price", "area_sqft",
    "bedrooms", "bathrooms", "address", "state", "area_name", "district_code",
    "build_year", "property_type", "tenure", "listing_agent",
    "listing_region", "listing_district", "listing_meta_json", "scraped_at",
    "raw_price_primary", "raw_price_fallback", "raw_price_display",
    "price_field_path", "currency", "payment_frequency", "price_qualifier",
    "price_semantic_type", "price_semantic_status", "parser_version",
    "source_payload_hash", "source_observed_at", "area_source_value",
    "area_source_unit", "area_unit_status", "bedrooms_raw", "bedrooms_status",
    "layout_type", "transaction_type", "transaction_type_status",
    "source_project_id", "canonical_project_id", "project_identity_status",
    "search_purpose", "price_original", "price_corrected_by_ai",
    "price_correction_status", "price_correction_reason",
    "price_correction_verified_at", "price_correction_evidence_hash",
]


def _listing_row(item: Mapping[str, Any], when: str) -> tuple:
    return (
        item.get("listing_id"), item.get("listing_url"),
        item.get("project_name", ""), item.get("price"),
        item.get("area_sqft"), item.get("bedrooms"), item.get("bathrooms"),
        item.get("address", ""), item.get("state", ""),
        item.get("area_name", ""), item.get("district_code", ""),
        item.get("build_year"), item.get("property_type", ""),
        item.get("tenure", ""), item.get("listing_agent", ""),
        item.get("listing_region", ""), item.get("listing_district", ""),
        item.get("listing_meta_json", ""), when,
        item.get("raw_price_primary", ""), item.get("raw_price_fallback", ""),
        item.get("raw_price_display", ""), item.get("price_field_path", ""),
        item.get("currency", ""), item.get("payment_frequency", ""),
        item.get("price_qualifier", ""), item.get("price_semantic_type", ""),
        item.get("price_semantic_status", ""), item.get("parser_version", ""),
        item.get("source_payload_hash", ""), item.get("source_observed_at", ""),
        item.get("area_source_value"), item.get("area_source_unit", ""),
        item.get("area_unit_status", ""), item.get("bedrooms_raw", ""),
        item.get("bedrooms_status", ""), item.get("layout_type", ""),
        item.get("transaction_type", ""),
        item.get("transaction_type_status", ""),
        item.get("source_project_id", ""),
        item.get("canonical_project_id", ""),
        item.get("project_identity_status", ""),
        item.get("search_purpose", "acquisition"),
        item.get("price_original"), item.get("price_corrected_by_ai", "no"),
        item.get("price_correction_status", ""),
        item.get("price_correction_reason", ""),
        item.get("price_correction_verified_at", ""),
        item.get("price_correction_evidence_hash", ""),
    )


def _upsert_listing_table(
    table: str, db_path: str, listings: list[dict], when: str,
) -> None:
    if not listings:
        return
    rows = [_listing_row(item, when) for item in listings]
    placeholders = ", ".join("?" for _ in SALE_LISTING_COLUMNS)
    update_clause = ", ".join(
        f"{column}=excluded.{column}"
        for column in SALE_LISTING_COLUMNS if column != "listing_id"
    )
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.executemany(
                f"""INSERT INTO {table}
                    ({", ".join(SALE_LISTING_COLUMNS)})
                    VALUES ({placeholders})
                    ON CONFLICT(listing_id) DO UPDATE SET {update_clause}""",
                rows,
            )
    finally:
        conn.close()


def upsert_reference_listings(
    db_path: str, listings: list[dict], scraped_at: str | None = None,
) -> None:
    """Store market-reference observations separately from acquisition data."""
    if not listings:
        return
    _upsert_listing_table(
        "sale_reference_listings", db_path, listings,
        scraped_at or utc_now_iso(),
    )


def get_all_reference_listings(db_path: str) -> list[dict]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM sale_reference_listings ORDER BY scraped_at DESC, listing_id DESC"
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    return [dict(row) for row in rows]


def record_rejected_sale_entries(
    db_path: str, entries: list[dict],
) -> None:
    """Persist raw search-card rejections for root-cause audit (never scored)."""
    if not entries:
        return
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.executemany(
                """INSERT OR REPLACE INTO sale_rejected_listings
                   (listing_id, listing_url, state, area_name, rejection_reason,
                    scraped_at, source_payload_hash, raw_payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        item.get("listing_id"), item.get("listing_url", ""),
                        item.get("state", ""), item.get("area_name", ""),
                        item.get("rejection_reason", ""),
                        item.get("scraped_at") or utc_now_iso(),
                        item.get("source_payload_hash", ""),
                        item.get("raw_payload_json", ""),
                    )
                    for item in entries
                ],
            )
    finally:
        conn.close()


def get_all_sale_listings(db_path: str) -> list[dict]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM sale_listings ORDER BY scraped_at DESC, listing_id DESC"
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def purge_stale_area_listings(db_path: str, state: str, area_name: str, before: str) -> int:
    """Remove listings not seen during a completed full refresh of one area."""
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            cur = conn.execute(
                "DELETE FROM sale_listings WHERE state = ? AND area_name = ? "
                "AND datetime(scraped_at) < datetime(?)",
                (state, area_name, before),
            )
            return cur.rowcount
    finally:
        conn.close()


# ── URLs and sale parsing ───────────────────────────────────────────────────

def build_sale_url(
    district_code: str | None, area_name: str | None,
    page: int = 1, config: dict | None = None,
    purpose: str = "acquisition",
) -> str:
    """Sale URL. Uses district code when available, otherwise a real keyword."""
    return pgb.build_search_url(
        "sale", page,
        district_code=district_code,
        freetext=None if district_code else area_name,
        config=config, purpose=purpose,
        include_price=False if purpose == "market_reference" else None,
    )


def _sale_layout(title: str, bedrooms: int | None) -> str:
    text = title.lower()
    for token, label in (
        ("dual key", "dual_key"), ("dual-key", "dual_key"),
        ("duplex", "duplex"), ("penthouse", "penthouse"),
        ("soho", "soho"), ("studio", "studio"),
    ):
        if token in text:
            return label
    if bedrooms == 0:
        return "studio"
    return "standard"


def parse_sale_listing_detailed(
    entry: dict, area_name: str, state: str,
    district_code: str | None, config: Mapping[str, Any] | None = None,
    *, mode: str = "acquisition", observed_at: str | None = None,
) -> tuple[dict | None, str, dict[str, Any]]:
    """Parse a sale card and return ``(row, rejection_reason, raw_meta)``.

    Rejections are explicit so raw payloads can be retained for audit.
    """
    listing_data: dict[str, Any] = {}
    try:
        listing_data = entry.get("listingData", {}) or {}
        listing_id = listing_data.get("id")
        price_details = pgb.parse_price_details(
            entry, listing_purpose="sale", observed_at=observed_at,
            config=config,
        )
        raw_meta = {
            "listing_id": listing_id,
            "listing_url": listing_data.get("url", "") or "",
            "source_payload_hash": price_details.get("source_payload_hash", ""),
            "raw_payload_json": json.dumps(
                entry, ensure_ascii=False, separators=(",", ":"), default=str,
            ),
        }
        if not listing_id:
            return None, "missing_listing_id", raw_meta

        type_code = pgb.listing_type_code(entry)
        if type_code and str(type_code).upper() not in {"SALE", "NEW"}:
            return None, "wrong_transaction_type", raw_meta
        if str(type_code or "").upper() == "NEW":
            transaction_type = "NEW_LAUNCH"
        elif str(type_code or "").upper() == "SALE":
            transaction_type = "SUBSALE"
        else:
            transaction_type = "UNKNOWN"
        transaction_type_status = "UNKNOWN" if transaction_type == "UNKNOWN" else "CONFIRMED"

        if price_details.get("price_semantic_status") == "INVALID":
            return None, "price_semantics_not_whole_unit_sale_price", raw_meta
        price = _num(price_details.get("price"))
        if price is None or price <= 0 or not math.isfinite(price):
            return None, "price_missing_or_non_positive", raw_meta
        if not (MIN_SALE_PRICE <= price <= MAX_SALE_PRICE):
            return None, "price_outside_broad_sanity_range", raw_meta
        cfg = (config or {}).get("scraper", {})
        apply_acquisition_filter = mode == "acquisition" or bool(
            (config or {}).get("market_reference", {}).get(
                "use_acquisition_price_filter", False
            )
        )
        if apply_acquisition_filter:
            min_price = float(cfg.get("min_price", 100_000))
            max_price = float(cfg.get("max_price", 1_000_000))
            if not (min_price <= price <= max_price):
                return None, "price_outside_acquisition_budget", raw_meta

        features = pgb.parse_listing_features(listing_data.get("listingFeatures"))
        structured_area = _num(listing_data.get("floorArea"))
        area_source_value = features.get("area_source_value")
        area_source_unit = features.get("area_source_unit", "")
        area_unit_status = features.get("area_unit_status", "unknown")
        area_sqft = features.get("area_sqft")
        if area_sqft is None and structured_area and area_source_value:
            if abs(structured_area - float(area_source_value)) <= max(
                1.0, float(area_source_value) * 0.02
            ):
                if area_unit_status == "sqm_converted":
                    area_sqft = structured_area * pgb.SQFT_PER_SQM
                elif area_unit_status == "sqft":
                    area_sqft = structured_area
        if area_sqft is None and structured_area and not area_source_value:
            area_source_value = structured_area
            area_unit_status = "unknown"
        if (
            area_sqft is not None and structured_area and area_source_value
            and area_unit_status in {"sqft", "sqm_converted", "converted_sqm"}
            and abs(float(area_source_value) - structured_area)
            > max(10.0, float(area_source_value) * 0.05)
        ):
            # Conflicting displayed and structured areas: retain raw values,
            # but do not silently choose one as sqft.
            area_sqft = None
            area_unit_status = "conflict"
        if area_source_value is not None and float(area_source_value) <= 0:
            return None, "area_missing_or_non_positive", raw_meta
        if area_sqft is not None and not (
            MIN_SALE_AREA_SQFT <= area_sqft <= MAX_SALE_AREA_SQFT
        ):
            return None, "area_outside_sanity_range", raw_meta
        if area_source_value is None:
            return None, "area_missing", raw_meta

        bedroom_source = (
            listing_data.get("bedrooms")
            if listing_data.get("bedrooms") not in (None, "")
            else features.get("bedrooms_raw", features.get("bedrooms"))
        )
        bedroom_info = pgb.parse_bedroom_text(bedroom_source)
        bedrooms = bedroom_info.get("bedrooms")
        bathrooms = _int(listing_data.get("bathrooms"))
        if bathrooms is None:
            bathrooms = features.get("bathrooms")

        standard = listing_data.get("additionalData", {}) or {}
        region = str(standard.get("regionText") or "").strip()
        if region and pgb.normalize_state(region) not in ALLOWED_REGIONS:
            log.debug("Skipping out-of-scope listing %s in %s", listing_id, region)
            return None, "out_of_scope_region", raw_meta

        property_type = (
            features.get("property_type")
            or (listing_data.get("property", {}) or {}).get("subTypeText")
            or ""
        )
        if property_type and property_type.lower() not in pgb.ALLOWED_PROPERTY_TYPES:
            return None, "unsupported_property_type", raw_meta

        tenure = features.get("tenure")
        if not tenure:
            tenure_code = str(standard.get("tenure") or "").upper()
            tenure = {"F": "Freehold", "L": "Leasehold"}.get(tenure_code, "")
        if not tenure:
            for badge in listing_data.get("badges", []) or []:
                text = str(badge.get("text") or "")
                if "freehold" in text.lower() or "leasehold" in text.lower():
                    tenure = text
                    break

        build_year = features.get("build_year")
        if build_year is None:
            build_year = pgb.parse_build_year_from_badges(listing_data.get("badges"))
        if build_year and not (1900 <= int(build_year) <= pgb.current_year() + 2):
            build_year = None

        agent_info = listing_data.get("agent", {}) or {}
        agent_name = agent_info.get("name", "") if isinstance(agent_info, dict) else ""
        title = str(listing_data.get("localizedTitle") or "").strip()
        property_data = listing_data.get("property", {}) or {}
        property_name = str(
            listing_data.get("propertyName") or property_data.get("name") or ""
        ).strip()
        project_name = property_name or title
        source_project_id = str(
            listing_data.get("propertyId")
            or listing_data.get("developmentId")
            or property_data.get("id")
            or standard.get("propertyId")
            or ""
        ).strip()
        identity_info = identity.project_identity({
            "project_name": project_name, "state": state,
            # The portal's own listing_region is authoritative; the search
            # scope state may be wrong for keyword areas configured in the
            # other state (e.g. Sunway Geo Residence under Kuala_Lumpur).
            "listing_region": region,
            "source_project_id": source_project_id,
        })
        layout_type = _sale_layout(title, bedrooms)
        listing_meta = {
            "listing_title": title,
            "project_title_raw": title,
            "property_name": property_name,
            "badges": listing_data.get("badges") or [],
            "features": listing_data.get("listingFeatures") or [],
            "price_pretty": listing_data.get("pricePretty"),
            "price_type": (standard.get("priceType") or ""),
            "price_details": {
                "price_semantic_type": price_details.get("price_semantic_type"),
                "price_semantic_status": price_details.get("price_semantic_status"),
                "price_qualifier": price_details.get("price_qualifier"),
                "raw_price_primary": price_details.get("raw_price_primary"),
                "raw_price_display": price_details.get("raw_price_display"),
            },
            "transaction_type": transaction_type,
            "transaction_type_status": transaction_type_status,
            "agent": agent_info,
            "agent_agency": agent_info.get("agencyName") if isinstance(agent_info, dict) else "",
            "agent_license": agent_info.get("license") if isinstance(agent_info, dict) else "",
            "agent_verified": agent_info.get("isVerified") if isinstance(agent_info, dict) else None,
        }

        return {
            "listing_id": listing_id,
            "listing_url": listing_data.get("url", "") or "",
            "project_name": project_name,
            "price": float(price),
            "area_sqft": float(area_sqft) if area_sqft is not None else None,
            "bedrooms": bedrooms,
            "bedrooms_raw": bedroom_info.get("bedrooms_raw", ""),
            "bedrooms_status": bedroom_info.get("bedrooms_status", "unknown"),
            "bathrooms": bathrooms,
            "address": listing_data.get("fullAddress", "") or "",
            "state": state,
            "area_name": area_name,
            "district_code": district_code or "",
            "build_year": int(build_year) if build_year else None,
            "property_type": property_type,
            "layout_type": layout_type,
            "tenure": tenure,
            "listing_agent": agent_name,
            "listing_region": region,
            "listing_district": (standard.get("districtText") or ""),
            "listing_meta_json": json.dumps(
                listing_meta, ensure_ascii=False, separators=(",", ":"),
            ),
            "raw_price_primary": price_details.get("raw_price_primary", ""),
            "raw_price_fallback": price_details.get("raw_price_fallback", ""),
            "raw_price_display": price_details.get("raw_price_display", ""),
            "price_field_path": price_details.get("price_field_path", ""),
            "currency": price_details.get("currency", ""),
            "payment_frequency": price_details.get("payment_frequency", ""),
            "price_qualifier": price_details.get("price_qualifier", ""),
            "price_semantic_type": price_details.get("price_semantic_type", ""),
            "price_semantic_status": price_details.get("price_semantic_status", ""),
            "parser_version": price_details.get("parser_version", ""),
            "source_payload_hash": price_details.get("source_payload_hash", ""),
            "source_observed_at": price_details.get("source_observed_at", "") or "",
            "area_source_value": area_source_value,
            "area_source_unit": area_source_unit,
            "area_unit_status": area_unit_status,
            "transaction_type": transaction_type,
            "transaction_type_status": transaction_type_status,
            "source_project_id": source_project_id,
            "canonical_project_id": identity_info["canonical_project_id"],
            "project_identity_status": identity_info["status"],
            "search_purpose": mode,
        }, "", raw_meta
    except Exception as exc:
        log.warning("Failed to parse sale listing: %s", exc)
        return None, f"parser_exception:{type(exc).__name__}", {
            "listing_id": listing_data.get("id"),
            "listing_url": listing_data.get("url", "") or "",
            "source_payload_hash": "",
            "raw_payload_json": json.dumps(entry, ensure_ascii=False, default=str),
        }


def parse_sale_listing(
    entry: dict, area_name: str, state: str,
    district_code: str | None, config: Mapping[str, Any] | None = None,
    *, mode: str = "acquisition", observed_at: str | None = None,
) -> dict | None:
    """Backward-compatible wrapper around the detailed parser."""
    row, _reason, _meta = parse_sale_listing_detailed(
        entry, area_name, state, district_code, config,
        mode=mode, observed_at=observed_at,
    )
    return row


def maintenance_psf_for(property_type: str, config: Mapping[str, Any]) -> float:
    costs_cfg = config.get("costs", {})
    mapping = costs_cfg.get("maintenance_fee_psf_by_type") or {}
    if property_type:
        for key, value in mapping.items():
            if str(key).lower() == str(property_type).lower():
                return float(value)
    return float(costs_cfg.get("maintenance_fee_default_psf", 0.35))


def verify_listing_live(
    url: str, listing_id: Any, scraper: cloudscraper.CloudScraper,
) -> dict[str, Any]:
    """Check whether a sale listing URL is still a live listing.

    PropertyGuru keeps returning HTTP 200 after a listing is removed, but
    redirects to a generic project page. A live listing page carries its own
    ``pageData.data.listingData`` object. Returns status active/inactive/
    check_failed and the current asking price where available.
    """
    result: dict[str, Any] = {
        "status": "check_failed",
        "current_price": None,
        "final_url": "",
        "reason": "",
    }
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host.endswith("propertyguru.com.my"):
        result["reason"] = "not a PropertyGuru https URL"
        return result
    try:
        response = scraper.get(url, timeout=30)
    except portal_access.PortalAccessRestricted:
        raise
    except Exception as exc:
        result["reason"] = f"request failed: {exc}"
        return result
    result["final_url"] = getattr(response, "url", "")
    if getattr(response, "status_code", None) != 200:
        status_code = getattr(response, "status_code", 0)
        result["status"] = "inactive" if status_code in {404, 410} else "check_failed"
        result["reason"] = f"HTTP {getattr(response, 'status_code', '?')}"
        return result
    if re.search(
        r"(?i)captcha|access denied|request blocked|verify you are human",
        str(getattr(response, "text", "") or ""),
    ):
        result["status"] = "check_failed"
        result["reason"] = "CAPTCHA or access-block page"
        return result
    try:
        page_data, _ = pgb.extract_page_payload(response.text)
        if not page_data:
            result["status"] = "check_failed"
            result["reason"] = "no page data (parser or access failure)"
            return result
        data = (page_data or {}).get("data", {}) or {}
        listing_data = data.get("listingData") or {}
        live_id = listing_data.get("listingId")
        if str(live_id) != str(listing_id):
            result["status"] = "inactive"
            result["reason"] = "listing redirects to a project/search page"
            return result
        if str(listing_data.get("statusCode") or "ACT").upper() != "ACT":
            result["status"] = "inactive"
            result["reason"] = f"status {listing_data.get('statusCode')}"
            return result
        price = listing_data.get("price")
        if price in (None, ""):
            result["reason"] = "listing page has no price"
            return result
        result["current_price"] = float(price)
        result["status"] = "active"
        return result
    except Exception as exc:
        result["reason"] = f"page parse failed: {exc}"
        return result


def select_verified_shortlist(
    eligible: list[dict], scraper: cloudscraper.CloudScraper,
    size: int, max_checks: int, delay: float,
) -> tuple[list[dict], dict]:
    """Keep top-ranked candidates that are live at an unchanged price.

    The checked-in sale data may be months old. Checking the top candidates
    before publishing avoids sending the user to 404/project pages. Checking
    every sale listing would be far too expensive.
    """
    selected: list[dict] = []
    counts: dict[str, int] = {
        "checked": 0, "active": 0, "inactive": 0,
        "price_changed": 0, "check_failed": 0,
    }
    for candidate in eligible:
        if len(selected) >= size or counts["checked"] >= max_checks:
            break
        counts["checked"] += 1
        checked_at = utc_now_iso()
        live = verify_listing_live(
            candidate.get("url", ""), candidate.get("listing_id"), scraper,
        )
        candidate["listing_verified_at"] = checked_at
        candidate["listing_status"] = live["status"]
        candidate["live_price"] = live["current_price"]
        if live["status"] != "active":
            counts[live["status"]] = counts.get(live["status"], 0) + 1
        else:
            old_price = float(candidate.get("price") or 0)
            current_price = float(live["current_price"])
            tolerance = max(1.0, old_price * 0.01)
            if abs(current_price - old_price) > tolerance:
                candidate["listing_status"] = "price_changed"
                counts["price_changed"] += 1
            else:
                counts["active"] += 1
                selected.append(candidate)
        if counts["checked"] % 25 == 0:
            log.info(
                "  live verification: %s checked, %s active, %s inactive, "
                "%s repriced, %s failed",
                counts["checked"], counts["active"], counts["inactive"],
                counts["price_changed"], counts["check_failed"],
            )
        if delay:
            time.sleep(delay)
    return selected, counts


# ── Sale scraping ───────────────────────────────────────────────────────────

def scrape_sale_page(
    url: str, scraper: cloudscraper.CloudScraper,
    delay: float = 2.0, max_retries: int = 3,
) -> tuple[list[dict], int, int, int] | None:
    """Fetch one search page. Returns (listings, total_pages, current, result_count)."""
    for attempt in range(1, max_retries + 1):
        budget = getattr(scraper, "budget", None)
        if budget is not None and budget.exhausted:
            log.warning("Request budget exhausted before fetching %s", url)
            return None
        page_label = "-"
        try:
            if "page=" in url:
                page_label = url.split("page=")[1].split("&")[0]
            log.info("  pg %s [attempt %s]", page_label, attempt)
            response = scraper.get(url, timeout=30)
            if delay:
                # The old code passed a delay into this function but never
                # actually slept after a successful request.
                time.sleep(delay)
            if response.status_code != 200:
                log.warning("HTTP %s, retrying...", response.status_code)
                time.sleep(delay * attempt)
                continue

            page_data, _ = pgb.extract_page_payload(response.text)
            if not page_data:
                log.warning("No __NEXT_DATA__ found, retrying...")
                time.sleep(delay)
                continue

            listings = pgb.page_listings(page_data)
            pagination = page_data.get("data", {}).get("paginationData", {}) or {}
            total_pages = _int(pagination.get("totalPages")) or 0
            current_page = _int(pagination.get("currentPage")) or 0
            result_count = pgb.page_result_count(page_data)
            if total_pages == 0 and result_count:
                total_pages = math.ceil(result_count / max(len(listings), 1))
            if not current_page:
                current_page = int(page_label) if str(page_label).isdigit() else 0
            return listings, total_pages, current_page, result_count

        except portal_access.PortalAccessRestricted:
            raise
        except Exception as exc:
            log.warning("Exception on attempt %s: %s", attempt, exc)
            time.sleep(delay * attempt)

    log.error("Failed to scrape page after %s retries", max_retries)
    return None


def scrape_sale_area(
    state: str, area_name: str, district_code: str | None,
    config: dict, scraper: cloudscraper.CloudScraper,
    db_path: str, resume: bool = True, *, purpose: str = "acquisition",
    collection_generation: str = "",
    generation_started_at: str = "",
    raw_sample_dir: str | None = None,
) -> int:
    """Scrape all sale pages for one area. Returns parsed listing count.

    Coverage is recorded explicitly.  A capped keyword search is never
    recorded as completed full-market coverage and never purges unseen
    listings.  Reference-mode ingestion writes to separate storage and does
    not reapply the investor acquisition price filter.
    """
    cfg = config.get("scraper", {})
    delay = float(cfg.get("request_delay_seconds", 2))
    max_keyword_pages = int(cfg.get("max_keyword_pages", 5))
    started_at = utc_now_iso()
    listing_type_key = "sale" if purpose == "acquisition" else "sale_reference"

    state_info = get_scrape_state(db_path, state, area_name, listing_type_key)
    last_page = 0
    total_pages = 0
    using_keyword = not district_code
    initial_url = build_sale_url(
        None if using_keyword else district_code, area_name, 1, config, purpose,
    )
    search_param_hash = _search_param_hash(initial_url)
    state_compatible = bool(
        resume and state_info
        and resume_state_compatible(state_info, search_param_hash, purpose=purpose)
        and str(state_info.get("collection_generation") or "")
        == str(collection_generation or "")
    )
    if state_compatible and state_info and not state_info["completed"]:
        # ``pages_fetched`` is the count of successfully fetched pages.  A
        # failed page records its attempt number in ``last_page`` but must be
        # retried on resume, not skipped.  Older compatible checkpoints use
        # the same semantics for successful progressive pages.
        last_page = min(
            int(state_info.get("last_page") or 0),
            int(state_info.get("pages_fetched") or 0),
        )
        total_pages = state_info["total_pages"]
        log.info("Resuming %s [%s] from page %s/%s", area_name, state, last_page + 1, total_pages)
    elif resume and state_info and state_info["completed"] and state_compatible:
        log.info(
            "Area %s [%s] already complete for this collection generation; skipping",
            area_name, state,
        )
        return 0
    elif resume and state_info and not state_compatible:
        log.warning(
            "Stored resume state is incompatible for %s [%s] "
            "(search parameters, parser/schema version, generation or legacy "
            "state); restarting this area from page 1",
            area_name, state,
        )

    page = last_page + 1
    max_pages = max_keyword_pages if not district_code else 999
    if purpose == "acquisition":
        sale_page_cap = int(
            config.get("scraper", {}).get("max_sale_pages_per_area", 0) or 0
        )
        if sale_page_cap > 0:
            max_pages = min(max_pages, sale_page_cap)
        if total_pages > 0:
            max_pages = min(max_pages, total_pages)
    else:
        # Reference collection is intentionally bounded per invocation, not
        # permanently capped at page N.  A cap of five formerly made every
        # later resume stop at page 5 and re-record CAPPED forever, so a
        # reference area with more than five pages could never complete.
        # Treat the cap as the number of *additional* pages one resume may
        # fetch; the cumulative coverage still ends only at the reported last
        # page (or a confirmed zero result).
        reference_page_cap = max(
            int(
                config.get("market_reference", {}).get(
                    "max_pages_per_area", 5
                )
            ),
            1,
        )
        max_pages = last_page + reference_page_cap
        if total_pages > 0:
            max_pages = min(max_pages, total_pages)
    listings_count = (
        int(state_info.get("parsed_count") or 0) if state_compatible else 0
    )
    pages_fetched = (
        int(state_info.get("pages_fetched") or 0) if state_compatible else 0
    )
    reported_result_count = (
        int(state_info.get("reported_result_count") or 0)
        if state_compatible else 0
    )
    rejected_counts: dict[str, int] = {}
    coverage_status = "IN_PROGRESS"
    completed = False
    rejected_entries: list[dict[str, Any]] = []
    if (
        resume
        and state_info
        and state_compatible
        and not state_info["completed"]
        and last_page >= max_pages
    ):
        log.info(
            "Area %s [%s] already reached the configured collection depth "
            "(%s pages); recording CAPPED coverage",
            area_name, state, max_pages,
        )
        upsert_scrape_state(
            db_path, state, area_name, listing_type_key, False, last_page,
            total_pages, coverage_status="CAPPED",
            search_param_hash=search_param_hash,
            expected_pages=total_pages, pages_fetched=pages_fetched,
            reported_result_count=reported_result_count,
            parsed_count=listings_count, rejected_counts=rejected_counts,
            observation_at=utc_now_iso(),
            collection_generation=collection_generation,
            parser_version=PARSER_VERSION,
            schema_version=SCRAPE_SCHEMA_VERSION,
        )
        return 0
    log.info("→ %s [%s] %s", area_name, state, district_code or "(keyword)")

    while True:
        url = build_sale_url(None if using_keyword else district_code, area_name, page, config)
        if purpose != "acquisition":
            url = build_sale_url(
                None if using_keyword else district_code, area_name, page, config,
                purpose,
            )
        result = scrape_sale_page(url, scraper, delay, int(cfg.get("max_retries", 3)))
        if result is None:
            log.error("Failed to scrape %s page %s; leaving area incomplete", area_name, page)
            coverage_status = "FAILED" if pages_fetched == 0 else "PARTIAL"
            upsert_scrape_state(
                db_path, state, area_name, listing_type_key, False, page,
                total_pages, coverage_status=coverage_status,
                search_param_hash=search_param_hash,
                expected_pages=total_pages, pages_fetched=pages_fetched,
                reported_result_count=reported_result_count,
                parsed_count=listings_count, rejected_counts=rejected_counts,
                observation_at=utc_now_iso(),
                collection_generation=collection_generation,
                parser_version=PARSER_VERSION,
                schema_version=SCRAPE_SCHEMA_VERSION,
            )
            break

        listings_raw, new_total, current_page, result_count = result
        pages_fetched += 1
        reported_result_count = max(reported_result_count, result_count)
        if raw_sample_dir and listings_raw:
            try:
                sample_dir = Path(raw_sample_dir)
                sample_dir.mkdir(parents=True, exist_ok=True)
                safe_area = re.sub(r"[^A-Za-z0-9_-]+", "_", area_name)
                sample_path = sample_dir / (
                    f"{purpose}_{state}_{safe_area}_page{page}.json"
                )
                sample_path.write_text(
                    json.dumps(
                        list(listings_raw[:5]), ensure_ascii=False,
                        separators=(",", ":"), default=str,
                    ),
                    encoding="utf-8",
                )
            except Exception as exc:
                log.debug("Could not save raw sample: %s", exc)

        # A stale/invalid live district code should fall back to keyword search
        # instead of silently recording an empty area.
        if (
            page == 1 and not using_keyword and result_count == 0
            and not listings_raw
        ):
            log.warning(
                "District code %s returned 0 listings for %s [%s]; retrying with keyword",
                district_code, area_name, state,
            )
            using_keyword = True
            district_code = None
            max_pages = max_keyword_pages
            search_param_hash = _search_param_hash(
                build_sale_url(None, area_name, 1, config, purpose)
            )
            continue

        total_pages = new_total if new_total > 0 else total_pages
        if total_pages > 0:
            max_pages = min(max_pages, total_pages)

        if total_pages == 0 and not listings_raw:
            log.info("No listings found for %s", area_name)
            coverage_status = "CONFIRMED_ZERO_RESULT"
            upsert_scrape_state(
                db_path, state, area_name, listing_type_key, True, page, 0,
                coverage_status=coverage_status,
                search_param_hash=search_param_hash,
                expected_pages=0, pages_fetched=pages_fetched,
                reported_result_count=reported_result_count,
                parsed_count=listings_count, rejected_counts=rejected_counts,
                observation_at=utc_now_iso(),
                collection_generation=collection_generation,
                parser_version=PARSER_VERSION,
                schema_version=SCRAPE_SCHEMA_VERSION,
            )
            # A confirmed zero-result search is not used to purge data: a
            # changed upstream filter can also produce zero results.
            break

        parsed = []
        for entry in listings_raw:
            observed_at = utc_now_iso()
            item, reason, raw_meta = parse_sale_listing_detailed(
                entry, area_name, state, district_code, config,
                mode=purpose, observed_at=observed_at,
            )
            if item:
                parsed.append(item)
            else:
                rejected_counts[reason] = rejected_counts.get(reason, 0) + 1
                rejected_entries.append({
                    "listing_id": raw_meta.get("listing_id"),
                    "listing_url": raw_meta.get("listing_url", ""),
                    "state": state,
                    "area_name": area_name,
                    "rejection_reason": reason,
                    "scraped_at": observed_at,
                    "source_payload_hash": raw_meta.get("source_payload_hash", ""),
                    "raw_payload_json": raw_meta.get("raw_payload_json", ""),
                })
        if purpose == "acquisition":
            upsert_sale_listings(db_path, parsed)
        else:
            upsert_reference_listings(db_path, parsed)
        listings_count += len(parsed)
        upsert_scrape_state(
            db_path, state, area_name, listing_type_key, False, page, total_pages,
            coverage_status="IN_PROGRESS",
            search_param_hash=search_param_hash,
            expected_pages=total_pages, pages_fetched=pages_fetched,
            reported_result_count=reported_result_count,
            parsed_count=listings_count, rejected_counts=rejected_counts,
            observation_at=utc_now_iso(),
            collection_generation=collection_generation,
            parser_version=PARSER_VERSION,
            schema_version=SCRAPE_SCHEMA_VERSION,
        )

        if page >= max_pages:
            label = f" [{district_code}]" if district_code else ""
            # Unknown pagination is not proof of an exhaustive result.  If
            # the reported last page is unavailable, a page-budget stop is a
            # cap (never COMPLETE), regardless of district-code or keyword
            # search mode.
            capped = bool(total_pages == 0 or page < total_pages)
            if capped:
                coverage_status = "CAPPED"
                completed = False
            else:
                coverage_status = "COMPLETE"
                completed = True
            log.info(
                "%s %s [%s]: %s parsed on %s/%s pages%s",
                coverage_status, area_name, state, listings_count, page,
                total_pages, label,
            )
            upsert_scrape_state(
                db_path, state, area_name, listing_type_key, completed, page,
                total_pages, coverage_status=coverage_status,
                search_param_hash=search_param_hash,
                expected_pages=total_pages, pages_fetched=pages_fetched,
                reported_result_count=reported_result_count,
                parsed_count=listings_count, rejected_counts=rejected_counts,
                observation_at=utc_now_iso(),
                collection_generation=collection_generation,
                parser_version=PARSER_VERSION,
                schema_version=SCRAPE_SCHEMA_VERSION,
            )
            if (
                completed and purpose == "acquisition"
                and (reported_result_count > 0 or total_pages > 0)
            ):
                # The generation watermark is stable across resume
                # invocations, so earlier observations from the same refresh
                # generation are never purged by a later resume.
                purged = purge_stale_area_listings(
                    db_path, state, area_name,
                    generation_started_at or started_at,
                )
                if purged:
                    log.info("  purged %s stale listings for %s", purged, area_name)
            break

        page += 1

    if rejected_entries:
        record_rejected_sale_entries(db_path, rejected_entries)
    return listings_count


# ── Rent scraping ───────────────────────────────────────────────────────────

def identity_reconciled_sale_rows(db_path: str) -> list[dict]:
    """Load sale rows with authoritative geography and audited source aliases.

    Collection target selection must use exactly the same canonical identity
    as the pipeline (not the stale pre-alias IDs stored in the sale table).
    ``conservative_source_aliases`` only merges one-to-one, single-name,
    single-geography source groups; ambiguous IDs stay unresolved and
    same-name projects in different states remain distinct.
    """
    rows = get_all_sale_listings(db_path)
    for row in rows:
        row["geographic_state"] = identity.geographic_state(row)
        canonical = str(row.get("canonical_project_id") or "")
        if row.get("source_project_id"):
            # Keep lookup in the audited source-ID namespace so the mapping
            # below can apply its one-to-one decision.
            if not canonical.startswith("source::"):
                row["canonical_project_id"] = identity.canonical_project_id(
                    str(row.get("project_name") or ""),
                    str(row.get("geographic_state") or ""),
                    source_project_id=row.get("source_project_id"),
                )
        else:
            desired = identity.canonical_project_id(
                str(row.get("project_name") or ""),
                str(row.get("geographic_state") or ""),
            )
            if desired != canonical:
                if canonical:
                    row["_identity_original_canonical_id"] = canonical
                row["canonical_project_id"] = desired
    identity.conservative_source_aliases(rows)
    return rows


def collect_unique_projects(db_path: str) -> list[dict]:
    """Canonical sale projects, excluding marketing-copy 'titles'.

    Identity is reconciled (authoritative portal geography + audited source-ID
    aliases) *before* choosing rent-search targets.  This prevents a source-ID
    and legacy alias of the same development from causing two network
    collections, and prevents a wrong search-scope state from overriding the
    portal's own listing_region.
    """
    rows = identity_reconciled_sale_rows(db_path)
    grouped: dict[str, list[dict]] = {}
    skipped = 0
    for row in rows:
        project_name = str(row.get("project_name") or "").strip()
        if not project_name:
            continue
        if pgb.is_marketing_title(project_name):
            skipped += 1
            continue
        canonical = str(row.get("canonical_project_id") or "")
        if not canonical:
            canonical = identity.canonical_project_id(
                project_name, str(row.get("geographic_state") or ""),
            )
        grouped.setdefault(canonical, []).append(row)
    projects: list[dict] = []
    for canonical, group in grouped.items():
        name_counts = Counter(
            str(row.get("project_name") or "") for row in group
        )
        project_name = sorted(
            name_counts.items(), key=lambda item: (-item[1], item[0]),
        )[0][0]
        state_counts = Counter(
            str(row.get("geographic_state") or row.get("state") or "")
            for row in group
        )
        state = sorted(
            state_counts.items(), key=lambda item: (-item[1], item[0]),
        )[0][0]
        projects.append({
            "project_name": project_name,
            "state": state,
            "canonical_project_id": canonical,
            "sale_listing_count": len(group),
        })
    projects.sort(key=lambda item: (
        -int(item.get("sale_listing_count") or 0),
        str(item.get("project_name") or ""),
        str(item.get("canonical_project_id") or ""),
    ))
    if skipped:
        log.info("Skipped %s marketing-title project names during rent search", skipped)
    return projects


def _project_rent_segment_shortage(
    state_db: str, rent_db: str, canonical_project_id: str | None,
    project_name: str, config: Mapping[str, Any],
    min_sale_units: int, min_high_rent: int,
) -> bool:
    """True when a promising sale segment lacks compatible rental evidence.

    The adaptive decision is based on the subject-aware compatible estimate
    for each sale segment, not on total project rental advertisement counts.
    """
    if not canonical_project_id:
        return False
    try:
        reconciled = identity_reconciled_sale_rows(state_db)
    except sqlite3.Error:
        return False
    if canonical_project_id:
        rows = [
            row for row in reconciled
            if str(row.get("canonical_project_id") or "") == str(canonical_project_id)
        ]
    else:
        rows = [
            row for row in reconciled
            if str(row.get("project_name") or "") == str(project_name)
        ]
    if not rows:
        return False
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        try:
            key = segments.segment_key(row, config)
        except Exception:
            continue
        groups.setdefault(key, []).append(row)
    try:
        lookup = rp.RentLookup(rent_db, config=config)
    except Exception:
        return False
    checked = 0
    for key in sorted(groups):
        group = groups[key]
        unique_units = {
            str(row.get("canonical_unit_id") or row.get("listing_id"))
            for row in group
        }
        if len(unique_units) < min_sale_units:
            continue
        areas = sorted(
            float(row["area_sqft"]) for row in group
            if row.get("area_sqft") not in (None, "")
        )
        if not areas:
            continue
        median_area = areas[len(areas) // 2]
        representative = group[0]
        result = lookup.lookup_compatible(
            project_name, representative.get("bedrooms"), median_area,
            canonical_project_id=canonical_project_id,
            property_type=representative.get("property_type"),
            layout_type=representative.get("layout_type"),
            config=config,
        )
        checked += 1
        if int(result.get("independent_rent_count") or 0) < min_high_rent:
            return True
        if checked >= 8:
            break
    return False


def scrape_rent_for_projects(
    projects: list[dict], config: dict, scraper: cloudscraper.CloudScraper,
    refresh: bool = False,
    *, state_db: str | None = None, rent_db: str | None = None,
) -> dict:
    """Refresh stale-project rents via direct keyword search."""
    db_path = str(rent_db or RENT_CACHE_DB)
    state_path = str(state_db or STATE_DB)
    rp.create_rent_cache_schema(db_path)
    cfg = config.get("scraper", {})
    ttl = int(cfg.get("rent_cache_ttl_days", 31))
    # A cache search timestamp may not outlive the evidence-age gate.  The
    # old 31-day TTL exceeded data_quality.max_rent_age_days (30) by a day.
    ttl = min(
        ttl, int(config.get("data_quality", {}).get("max_rent_age_days", 30)),
    )
    max_pages = int(cfg.get("max_rent_pages", 2))
    adaptive_max_pages = int(cfg.get("adaptive_rent_max_pages", max_pages))
    adaptive_budget = int(cfg.get("adaptive_rent_request_budget", 0))
    adaptive_used = 0
    min_high_rent = int(
        config.get("rent_matching", {}).get("min_high_confidence_comps", 5)
    )
    min_promising_sale_units = int(
        config.get("project_ranking", {}).get("thresholds", {}).get(
            "min_credible_sale_units", 5
        )
    )
    delay = float(cfg.get("rent_request_delay_seconds", 0.5))
    searched = refreshed = skipped = failed = 0
    budget = getattr(scraper, "budget", None)

    rent_pbar = tqdm(projects, desc="Phase C", unit="proj", leave=True,
                     bar_format="{desc}: {n_fmt}/{total_fmt} [{elapsed}<{remaining}]")
    for proj in rent_pbar:
        if budget is not None and budget.exhausted:
            log.warning(
                "Request budget exhausted; stopping rent refresh with "
                "%s projects not attempted", max(len(projects) - searched, 0),
            )
            break
        project_name = proj["project_name"]
        canonical_project_id = proj.get("canonical_project_id")
        state = proj.get("state")
        rent_pbar.set_postfix_str(project_name[:35], refresh=False)
        promising = int(proj.get("sale_listing_count") or 0) >= min_promising_sale_units
        if not refresh and rp.is_project_rent_fresh(
            db_path, project_name, ttl, canonical_project_id=canonical_project_id,
            config=config,
        ):
            # Freshness also requires compatible segment coverage: a project
            # can have a freshly timestamped cache that is unusable for its
            # promising sale segment (or consists solely of legacy rows).
            shortage = False
            if promising:
                shortage = _project_rent_segment_shortage(
                    state_path, db_path, canonical_project_id, project_name,
                    config, min_promising_sale_units, min_high_rent,
                )
            if not shortage:
                skipped += 1
                continue

        searched += 1
        try:
            listings, meta = rp.scrape_rent_by_project(
                project_name, scraper, delay=delay, max_pages=max_pages, config=config,
                canonical_project_id=canonical_project_id, state=state,
            )
            rp.replace_project_rents(
                db_path, project_name, listings, searched_at=utc_now_iso(), meta=meta,
                canonical_project_id=canonical_project_id, state=state,
                config=config,
            )
            # Adaptive extra pages only for projects with enough sale coverage
            # whose compatible rent evidence is still below the high-confidence
            # count.  The decision is driven by compatible *segment* evidence
            # shortages, not merely the total number of advertisements.
            expected_pages = int(meta.get("expected_pages") or 0)
            segment_shortage = False
            if promising:
                segment_shortage = _project_rent_segment_shortage(
                    state_path, db_path, canonical_project_id, project_name,
                    config, min_promising_sale_units, min_high_rent,
                )
            if (
                promising
                and (len(listings) < min_high_rent or segment_shortage)
                and adaptive_max_pages > max_pages
                and adaptive_used < adaptive_budget
                and expected_pages > max_pages
            ):
                extra_pages = min(
                    adaptive_max_pages,
                    max_pages + (adaptive_budget - adaptive_used),
                )
                if extra_pages > max_pages:
                    adaptive_used += extra_pages - max_pages
                    listings, meta = rp.scrape_rent_by_project(
                        project_name, scraper, delay=delay,
                        max_pages=extra_pages, config=config,
                        canonical_project_id=canonical_project_id, state=state,
                    )
                    rp.replace_project_rents(
                        db_path, project_name, listings, searched_at=utc_now_iso(),
                        meta=meta, canonical_project_id=canonical_project_id,
                        state=state, config=config,
                    )
            # When no adaptive fetch was needed, the initial replace above is
            # the final state.
            refreshed += 1
            if listings:
                log.debug("  rent %s: %s listings", project_name, len(listings))
        except portal_access.PortalAccessRestricted:
            raise
        except Exception as exc:
            failed += 1
            log.warning("Rent refresh failed for %s (old cache preserved): %s", project_name, exc)

    rent_pbar.close()
    result = {
        "projects": len(projects), "searched": searched,
        "refreshed": refreshed, "skipped_fresh": skipped, "failed": failed,
        "adaptive_extra_pages_used": adaptive_used,
    }
    log.info("Rent refresh summary: %s", result)
    return result


# ── Metrics and scoring ─────────────────────────────────────────────────────

def deduplicate_listings(listings: list[dict]) -> list[dict]:
    """Deduplicate only *confirmed* identical advertisements.

    Two distinct units with identical price, bedrooms and area are retained.
    A reliable physical-unit identifier (explicit unit token or photo hash)
    may merge advertisements; a price/size fingerprint may not.  Possible
    duplicate clusters are reported separately without dropping rows.
    """
    seen_ids: set[Any] = set()
    seen_urls: set[str] = set()
    seen_physical: set[str] = set()
    deduped = []
    for item in listings:
        listing_id = item.get("listing_id")
        if listing_id in seen_ids:
            continue
        seen_ids.add(listing_id)

        url = str(item.get("listing_url") or "").strip()
        if url:
            if url in seen_urls:
                continue
            seen_urls.add(url)

        if item.get("project_name"):
            if not item.get("canonical_project_id"):
                item["canonical_project_id"] = identity.canonical_project_id(
                    item.get("project_name", ""), item.get("state", ""),
                )
            physical = identity.possible_duplicate_key(item)
            if physical:
                if physical in seen_physical:
                    continue
                seen_physical.add(physical)
            item["possible_duplicate_cluster_id"] = physical
        deduped.append(item)
    log.info("Dedup: %s → %s unique sale listings", len(listings), len(deduped))
    return deduped


def _psf_median(
    records: list[tuple[int, float]], listing_id: Any, min_count: int = 3,
) -> tuple[float | None, int]:
    values = [psf for item_id, psf in records if item_id != listing_id]
    if len(values) < min_count:
        return None, len(values)
    return round(statistics.median(values), 2), len(values)


def _confidence_rank(confidence: str) -> int:
    return {"none": 0, "low": 1, "medium": 2, "high": 3}.get(confidence, 0)


def _listing_meta_fields(item: Mapping[str, Any]) -> dict[str, Any]:
    """Search-card metadata retained for v3 credibility checks."""
    meta: dict[str, Any] = {}
    raw = item.get("listing_meta_json")
    if raw:
        try:
            meta = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            meta = {}
    agent = meta.get("agent") if isinstance(meta.get("agent"), dict) else {}
    return {
        "listing_title": meta.get("listing_title") or item.get("project_name", ""),
        "listing_badges": meta.get("badges") or [],
        "listing_features": meta.get("features") or [],
        "listing_meta_json": raw or "",
        "price_pretty": meta.get("price_pretty") or "",
        "price_type": meta.get("price_type") or "",
        "agent_agency": meta.get("agent_agency") or agent.get("agencyName") or "",
        "agent_license": meta.get("agent_license") or agent.get("license") or "",
        "agent_verified": meta.get("agent_verified", agent.get("isVerified")),
    }


def _base_unscored(item: dict, reason: str) -> dict:
    price = _num(item.get("price"))
    area = _num(item.get("area_sqft"))
    row = {
        "unscored_reason": reason,
        "project_name": item.get("project_name", ""),
        "address": item.get("address", ""),
        "state": item.get("state", ""),
        "area_name": item.get("area_name", ""),
        "listing_region": item.get("listing_region", ""),
        "geographic_state": item.get("geographic_state", ""),
        "listing_district": item.get("listing_district", ""),
        "price": price,
        "psf": round(price / area, 2) if price and area else None,
        "area_sqft": area,
        "bedrooms": _bedroom_count(item.get("bedrooms")),
        "bathrooms": item.get("bathrooms"),
        "build_year": item.get("build_year"),
        "property_type": item.get("property_type", ""),
        "tenure": item.get("tenure", ""),
        "listing_id": item.get("listing_id"),
        "url": item.get("listing_url", ""),
        "listing_agent": item.get("listing_agent", ""),
        "sale_scraped_at": item.get("scraped_at", ""),
        "canonical_project_id": item.get("canonical_project_id") or "",
        "canonical_unit_id": "",
        "credibility_score": None,
        "risk_level": "",
        "risk_reasons": "",
        "risk_evidence": "",
        "comparable_price": None,
        "comparable_psf": None,
        "comparable_count": 0,
        "price_anomaly_pct": None,
        "credibility_eligible": "",
        "requires_manual_verification": "",
        "verification_status": "",
        "verification_source": "",
        "verification_checked_at": "",
        "default_shortlist_eligible": "no",
        "price_semantic_type": item.get("price_semantic_type", ""),
        "price_semantic_status": item.get("price_semantic_status", ""),
        "price_qualifier": item.get("price_qualifier", ""),
        "raw_price_primary": item.get("raw_price_primary", ""),
        "raw_price_fallback": item.get("raw_price_fallback", ""),
        "raw_price_display": item.get("raw_price_display", ""),
        "price_field_path": item.get("price_field_path", ""),
        "parser_version": item.get("parser_version", ""),
        "source_payload_hash": item.get("source_payload_hash", ""),
        "source_observed_at": item.get("source_observed_at", ""),
        "area_unit_status": item.get("area_unit_status", ""),
        "area_source_value": item.get("area_source_value"),
        "area_source_unit": item.get("area_source_unit", ""),
        "bedrooms_raw": item.get("bedrooms_raw", ""),
        "bedrooms_status": item.get("bedrooms_status", ""),
        "transaction_type": item.get("transaction_type", ""),
        "transaction_type_status": item.get("transaction_type_status", ""),
        "source_project_id": item.get("source_project_id", ""),
        "layout_type": item.get("layout_type", ""),
        "rent_confidence": "",
        "rent_basis": "",
        "rent_estimate_eligible": False,
        "rent_exclusion_reason": "",
        "compatible_rent_count": 0,
        "independent_rent_count": 0,
    }
    row.update(_listing_meta_fields(item))
    for field in UNSCORED_FIELDS:
        row.setdefault(field, "")
    return row


def _backfill_provenance(item: dict, config: Mapping[str, Any]) -> None:
    """Recover retained metadata for legacy rows without inventing semantics."""
    meta: dict[str, Any] = {}
    try:
        raw = item.get("listing_meta_json")
        if raw:
            meta = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (TypeError, ValueError):
        meta = {}
    if item.get("price_semantic_status") not in {"SUPPORTED", "UNRESOLVED", "INVALID"}:
        price_value = item.get("price")
        if price_value not in (None, ""):
            entry = {
                "listingData": {
                    "id": item.get("listing_id"),
                    "localizedTitle": meta.get("listing_title") or item.get("project_name", ""),
                    "price": {
                        "value": price_value,
                        **(
                            {"pretty": meta.get("price_pretty")}
                            if meta.get("price_pretty") else {}
                        ),
                    },
                    "additionalData": {
                        "priceType": meta.get("price_type") or "",
                    },
                },
                "gaProduct": {},
            }
            details = pgb.parse_price_details(
                entry, listing_purpose="sale", config=config,
            )
            item["price_semantic_type"] = details.get("price_semantic_type", "")
            item["price_semantic_status"] = details.get("price_semantic_status", "")
            item["price_qualifier"] = details.get("price_qualifier", "")
            item["raw_price_primary"] = details.get("raw_price_primary", "")
            item["raw_price_fallback"] = details.get("raw_price_fallback", "")
            item["raw_price_display"] = details.get("raw_price_display", "")
            item["price_field_path"] = details.get("price_field_path", "")
            item["parser_version"] = (
                f"{details.get('parser_version', '3.1.0')}+legacy_backfill"
            )
            item["source_payload_hash"] = details.get("source_payload_hash", "")
            item["currency"] = details.get("currency", "")
            item["payment_frequency"] = details.get("payment_frequency", "")
        else:
            item["price_semantic_status"] = "INVALID"
    if not item.get("area_unit_status"):
        features = pgb.parse_listing_features(meta.get("features"))
        area = item.get("area_sqft")
        feature_area = features.get("area_sqft")
        if area and feature_area and abs(float(area) - float(feature_area)) <= max(
            10.0, float(area) * 0.03
        ):
            item["area_source_value"] = features.get("area_source_value")
            item["area_source_unit"] = features.get("area_source_unit", "")
            item["area_unit_status"] = features.get("area_unit_status", "unknown")
        else:
            item["area_unit_status"] = "unknown"
    if not item.get("transaction_type"):
        item["transaction_type"] = meta.get("transaction_type") or "UNKNOWN"
        item["transaction_type_status"] = meta.get("transaction_type_status") or (
            "UNKNOWN" if item["transaction_type"] == "UNKNOWN" else "CONFIRMED"
        )
    if not item.get("source_project_id"):
        item["source_project_id"] = meta.get("source_project_id") or ""
    if not item.get("canonical_project_id"):
        item["canonical_project_id"] = identity.canonical_project_id(
            item.get("project_name", ""), item.get("state", ""),
            source_project_id=item.get("source_project_id"),
        )
    if not item.get("bedrooms_raw"):
        item["bedrooms_raw"] = str(item.get("bedrooms")) if item.get("bedrooms") is not None else ""
    if not item.get("bedrooms_status"):
        beds = _bedroom_count(item.get("bedrooms"))
        item["bedrooms_status"] = (
            "unknown" if beds is None else ("studio" if beds == 0 else "known")
        )
    if not item.get("layout_type"):
        item["layout_type"] = _sale_layout(
            str(meta.get("listing_title") or item.get("project_name") or ""),
            _bedroom_count(item.get("bedrooms")),
        )


RENT_RESULT_FIELDS = (
    "monthly_rent", "raw_median_asking_rent", "estimated_asking_rent",
    "estimated_contract_rent", "indicative_estimated_contract_rent",
    "rent_haircut_pct", "rent_source", "rent_basis", "rent_confidence",
    "rent_sample_count", "compatible_rent_count", "independent_rent_count",
    "rent_psf", "area_adjusted_asking_rent", "estimator_disagreement",
    "estimator_disagreement_pct", "rent_estimate_eligible",
    "rent_exclusion_reason", "rent_exclusion_codes", "rent_evidence_gaps",
    "rent_evidence_gap_codes", "matched_rent_listing_ids",
    "matched_rent_unit_ids", "matched_area_min", "matched_area_max",
    "matched_bedrooms", "rent_dispersion", "rent_dispersion_basis",
    "rent_observation_age", "rent_data_as_of",
    "indicative_area_expanded_asking_rent", "indicative_area_expanded_count",
    "indicative_area_expanded_confidence",
    "cross_bedroom_indicative_asking_rent", "cross_bedroom_indicative_count",
    "cross_bedroom_indicative_confidence",
    "cross_bedroom_indicative_rank_eligible",
    "layout_unknown_count", "furnishing_unknown_count",
    "property_type_unknown_count", "layout_assumption_disclosed",
)


def _attach_rent_fields(row: dict, rent: Mapping[str, Any]) -> None:
    for key in RENT_RESULT_FIELDS:
        if key in rent:
            value = rent[key]
            if isinstance(value, (list, tuple)):
                value = "; ".join(str(item) for item in value)
            row[key] = value


def calculate_all_metrics(
    state_db: str, config: dict, *, rent_db: str | None = None,
) -> tuple[list[dict], list[dict]]:
    """Join compatible rents, compute financials and legacy scores.

    The reference engine and v3.1 eligibility are applied by the pipeline;
    this function creates the row-level financial facts and conservative
    compatible rent estimate.  Returns ``(scored, unscored)``.
    """
    loan_cfg = config.get("loan", {})
    costs_cfg = config.get("costs", {})
    rent_cfg = config.get("rent", {})
    acquisition_cfg = config.get("acquisition", {})
    networth_cfg = config.get("net_worth_5y", {})
    scoring_cfg = config.get("scoring", {})
    weights = scoring_cfg.get("weights", {})
    thresholds = scoring_cfg.get("thresholds", {})
    mrt_scores = scoring_cfg.get("mrt_manual_scores", {})
    shortlist_cfg = config.get("shortlist", {})
    min_shortlist_confidence = str(shortlist_cfg.get("min_rent_confidence", "medium"))
    max_shortlist_gross_yield = float(shortlist_cfg.get("max_gross_yield_pct", 15.0))
    sinking_pct = float(networth_cfg.get("sinking_fund_percent_of_maintenance", 10.0))
    renovation_psf = float(networth_cfg.get("renovation_cost_per_sqft", 30.0))

    score_mod.validate_weights(weights)
    haircut = float(rent_cfg.get("achieved_haircut_percent", 5.0))
    maintenance_default = float(costs_cfg.get("maintenance_fee_default_psf", 0.35))
    stress_rate = float(loan_cfg.get("stress_interest_rate_percent", 5.1))
    tax_insurance = float(costs_cfg.get("tax_insurance_monthly", 150.0))
    repairs_pct = float(costs_cfg.get("repairs_buffer_percent", 5.0))
    vacancy_pct = float(costs_cfg.get("vacancy_buffer_percent", 8.33))
    agent_fee_pct = float(costs_cfg.get("agent_fee_percent", 0.0))
    tenant_months = float(costs_cfg.get("tenant_placement_months_per_year", 0.0))
    net_yield_perfect = float(thresholds.get("net_yield_perfect", 3.0))
    cash_flow_perfect = float(thresholds.get("cash_flow_perfect", 500.0))
    demand_full_count = int(thresholds.get("rental_demand_full_count", 30))
    quality_min_year = int(thresholds.get("building_quality_min_year", 2008))
    quality_max_year = int(thresholds.get("building_quality_max_year", pgb.current_year()))

    all_sale = deduplicate_listings(get_all_sale_listings(state_db))
    for item in all_sale:
        _backfill_provenance(item, config)
        item["geographic_state"] = identity.geographic_state(item)
    rent_lookup = rp.RentLookup(
        str(rent_db or RENT_CACHE_DB),
        min_psf_comparables=int(rent_cfg.get("min_psf_comparables", 3)),
        max_psf_fallback_bedrooms=int(rent_cfg.get("psf_fallback_max_bedrooms", 3)),
        config=config,
    )
    # Legacy rows use a state/name canonical ID; source-ID rows use the portal
    # development ID.  Apply only the conservative, one-to-one, geography
    # qualified crosswalk described by identity.conservative_source_aliases.
    identity.conservative_source_aliases(
        all_sale, known_project_ids=set(rent_lookup.by_project),
    )

    valid_sale: list[dict] = []
    unscored: list[dict] = []
    for item in all_sale:
        price = _num(item.get("price"))
        area = _num(item.get("area_sqft"))
        if not price or not area or price <= 0 or area <= 0:
            unscored.append(_base_unscored(item, "missing price or built-up area"))
            continue
        if pgb.is_marketing_title(item.get("project_name", "")):
            unscored.append(_base_unscored(item, "marketing title used as project name"))
            continue
        if item.get("price_semantic_status") != "SUPPORTED":
            unscored.append(_base_unscored(
                item, "sale price semantics are not a supported whole-unit price",
            ))
            continue
        valid_sale.append(item)

    # Comparable price/supply groups. Exclude the subject listing when
    # calculating each comparison; the old version included the listing itself.
    project_all: dict[str, list[tuple[Any, float]]] = {}
    project_bed: dict[tuple[str, int], list[tuple[Any, float]]] = {}
    project_counts: dict[str, int] = {}
    for item in valid_sale:
        project = item.get("canonical_project_id") or identity.canonical_project_id(
            item.get("project_name", ""), item.get("state", ""),
        )
        item["canonical_project_id"] = project
        price = float(item["price"])
        area = float(item["area_sqft"])
        psf = price / area
        project_all.setdefault(project, []).append((item["listing_id"], psf))
        project_counts[project] = project_counts.get(project, 0) + 1
        bedrooms = _bedroom_count(item.get("bedrooms"))
        if bedrooms is not None:
            project_bed.setdefault((project, bedrooms), []).append((item["listing_id"], psf))

    results: list[dict] = []
    for item in valid_sale:
        project = item.get("canonical_project_id") or identity.canonical_project_id(
            item.get("project_name", ""), item.get("state", ""),
        )
        bedrooms = _bedroom_count(item.get("bedrooms"))
        area_sqft = float(item["area_sqft"])
        price = float(item["price"])
        psf = round(price / area_sqft, 2)
        listing_id = item["listing_id"]

        unit_token = item.get("unit_token") or identity.extract_unit_token(
            item.get("listing_title"), item.get("listing_meta_json"),
            item.get("address"),
        )
        canonical_unit_id = identity.canonical_unit_id(
            project, bedrooms, item.get("bathrooms"), area_sqft, price,
            listing_id=listing_id, unit_token=unit_token,
        )
        rent = rent_lookup.lookup_compatible(
            item.get("project_name"), bedrooms, area_sqft,
            canonical_project_id=project,
            property_type=item.get("property_type"),
            layout_type=item.get("layout_type"),
            subject=item, config=config,
        )
        if not rent.get("monthly_rent"):
            row = _base_unscored(item, "no compatible medium/high rent estimate")
            row["canonical_project_id"] = project
            row["canonical_unit_id"] = canonical_unit_id
            _attach_rent_fields(row, rent)
            row["rent_scraped_at"] = rent.get("rent_data_as_of", "")
            row["rent_observed_at"] = rent.get("rent_data_as_of", "")
            row["rent_listing_count"] = int(
                (rent_lookup.stats.get(project) or {}).get("listing_count") or 0
            )
            unscored.append(row)
            continue

        rent_asking = float(rent.get("raw_median_asking_rent") or rent["monthly_rent"])
        # Lookup has already applied the configured haircut exactly once.
        monthly_rent = float(rent["monthly_rent"])
        if monthly_rent <= 0:
            row = _base_unscored(item, "rent estimate after haircut is zero")
            row["canonical_project_id"] = project
            row["canonical_unit_id"] = canonical_unit_id
            _attach_rent_fields(row, rent)
            row["rent_observed_at"] = rent.get("rent_data_as_of", "")
            unscored.append(row)
            continue

        maintenance_psf = maintenance_psf_for(item.get("property_type", ""), config)
        cash = loan_mod.net_monthly_cash_flow(
            monthly_rent=monthly_rent,
            purchase_price=price,
            down_payment_pct=float(loan_cfg.get("down_payment_percent", 10)),
            annual_rate_pct=float(loan_cfg.get("interest_rate_percent", 4.1)),
            tenure_years=int(loan_cfg.get("tenure_years", 35)),
            area_sqft=area_sqft,
            maintenance_psf=maintenance_psf,
            repairs_pct=repairs_pct,
            vacancy_pct=vacancy_pct,
            tax_insurance_monthly=tax_insurance,
            agent_fee_pct=agent_fee_pct,
            tenant_placement_months_per_year=tenant_months,
            stress_annual_rate_pct=stress_rate,
            acquisition_config=acquisition_cfg,
            sinking_fund_percent_of_maintenance=sinking_pct,
            renovation_cost=area_sqft * renovation_psf,
        )

        comparable_records = project_bed.get((project, bedrooms)) if bedrooms is not None else None
        comp_median, comp_count = (None, 0)
        if comparable_records:
            comp_median, comp_count = _psf_median(comparable_records, listing_id)
        if comp_median is None:
            comp_median, comp_count = _psf_median(project_all.get(project, []), listing_id)
        price_score = score_mod.score_price_vs_similar(psf, comp_median or 0.0)

        all_project_records = project_all.get(project, [])
        project_median_psf, _ = _psf_median(all_project_records, listing_id, min_count=2)

        rent_count = int(rent_lookup.stats.get(project, {}).get("listing_count") or 0)
        # Competition count: active similar sale listings (same project and
        # bedroom when available; otherwise the whole project), excluding self.
        competition_count = comp_count
        cf_score = score_mod.score_cash_flow(
            cash["net_monthly_cash_flow"], cash_flow_perfect,
        )
        yield_score = score_mod.score_net_yield(
            cash["net_yield_pct"], net_yield_perfect,
        )
        demand_score = score_mod.score_rental_demand(rent_count, demand_full_count)
        mrt_value = mrt_scores.get(
            pgb.area_key(item.get("state", ""), item.get("area_name", "")),
            mrt_scores.get(item.get("area_name", ""), mrt_scores.get("default", 5)),
        )
        mrt_score = score_mod.score_mrt_access(float(mrt_value))
        comp_score = score_mod.score_competition(competition_count)
        quality_score = score_mod.score_building_quality(
            _int(item.get("build_year")), quality_min_year, quality_max_year,
        )
        total_score = score_mod.compute_weighted_score(
            cash_flow_score=cf_score,
            net_yield_score=yield_score,
            rental_demand_score=demand_score,
            price_vs_similar_score=price_score,
            mrt_score=mrt_score,
            competition_score=comp_score,
            quality_score=quality_score,
            weights=weights,
        )

        confidence = rent["rent_confidence"]
        eligible = (
            _confidence_rank(confidence) >= _confidence_rank(min_shortlist_confidence)
            and (max_shortlist_gross_yield <= 0
                 or cash["gross_yield_pct"] <= max_shortlist_gross_yield)
        )
        notes = [
            f"rent={rent['rent_basis']}", f"rent_conf={confidence}",
            f"haircut={haircut:g}%",
        ]
        if rent["rent_basis"] == "psf_fallback":
            notes.append("rent from project PSF, not a same-bedroom comp")
        if comp_median is None:
            notes.append("no price comparable (neutral price score)")
        if _int(item.get("build_year")) is None:
            notes.append("missing build year (neutral quality score)")
        if (
            max_shortlist_gross_yield > 0
            and cash["gross_yield_pct"] > max_shortlist_gross_yield
        ):
            notes.append(
                f"gross yield {cash['gross_yield_pct']:.2f}% exceeds the "
                f"{max_shortlist_gross_yield:g}% plausibility cap — verify this listing manually"
            )

        result = {
            "total_score": total_score,
            "shortlist_eligible": "yes" if eligible else "no",
            "data_notes": "; ".join(notes),
            "project_name": item.get("project_name", ""),
            "address": item.get("address", ""),
            "state": item.get("state", ""),
            "area_name": item.get("area_name", ""),
            "listing_region": item.get("listing_region", ""),
            "geographic_state": item.get("geographic_state", ""),
            "listing_district": item.get("listing_district", ""),
            "price": price,
            "psf": psf,
            "area_sqft": area_sqft,
            "bedrooms": bedrooms,
            "bathrooms": item.get("bathrooms"),
            "build_year": item.get("build_year"),
            "property_type": item.get("property_type", ""),
            "tenure": item.get("tenure", ""),
            "monthly_rent": monthly_rent,
            "rent_asking": rent_asking,
            "rent_basis": rent["rent_basis"],
            "rent_confidence": confidence,
            "rent_sample_count": rent["independent_rent_count"],
            "rent_source": rent["rent_source"],
            "rent_listing_count": rent_count,
            "sale_listing_count": competition_count,
            "project_listing_count": project_counts.get(project, 0),
            "project_median_psf": project_median_psf,
            "price_comp_median_psf": comp_median,
            "price_comp_count": comp_count,
            "maintenance_psf": maintenance_psf,
            "monthly_maintenance": cash["monthly_maintenance"],
            "monthly_repairs": cash["monthly_repairs"],
            "monthly_vacancy": cash["monthly_vacancy"],
            "monthly_tax_insurance": cash["monthly_tax_insurance"],
            "monthly_agent_fee": cash["monthly_agent_fee"],
            "monthly_tenant_placement": cash["monthly_tenant_placement"],
            "monthly_sinking_fund": cash.get("monthly_sinking_fund", 0.0),
            "monthly_operating_costs_excluding_sinking": cash.get(
                "monthly_operating_costs_excluding_sinking"
            ),
            "down_payment": cash["down_payment"],
            "loan_amount": cash["loan_amount"],
            "monthly_loan": cash["monthly_loan_repayment"],
            "monthly_operating_costs": cash["monthly_operating_costs"],
            "total_monthly_costs": cash["total_monthly_costs"],
            "net_monthly_cash_flow": cash["net_monthly_cash_flow"],
            "net_monthly_cash_flow_including_sinking": cash.get(
                "net_monthly_cash_flow_including_sinking"
            ),
            "monthly_noi": cash["monthly_noi"],
            "annual_rent": cash["annual_rent"],
            "annual_noi": cash["annual_noi"],
            "gross_yield_pct": cash["gross_yield_pct"],
            "net_yield_pct": cash["net_yield_pct"],
            "net_yield_pct_excluding_sinking": cash.get(
                "net_yield_pct_excluding_sinking"
            ),
            "cash_on_cash_return_pct": cash["cash_on_cash_return_pct"],
            "cash_on_cash_return_pct_legacy": cash.get(
                "cash_on_cash_return_pct_legacy"
            ),
            "cash_invested_excluding_renovation": cash.get(
                "cash_invested_excluding_renovation"
            ),
            "dscr": cash["dscr"],
            "cash_invested": cash["cash_invested"],
            "transfer_stamp_duty": cash["transfer_stamp_duty"],
            "loan_stamp_duty": cash["loan_stamp_duty"],
            "spa_legal_fee": cash["spa_legal_fee"],
            "loan_legal_fee": cash["loan_legal_fee"],
            "valuation_fee": cash["valuation_fee"],
            "misc_acquisition_fees": cash["misc_acquisition_fees"],
            "total_acquisition_costs": cash["total_acquisition_costs"],
            "interest_rate_pct": cash["interest_rate_pct"],
            "stress_interest_rate_pct": cash["stress_interest_rate_pct"],
            "stress_monthly_loan_repayment": cash["stress_monthly_loan_repayment"],
            "stress_net_monthly_cash_flow": cash["stress_net_monthly_cash_flow"],
            "stress_dscr": cash["stress_dscr"],
            "net_monthly_cash_flow_excluding_sinking": cash.get(
                "net_monthly_cash_flow_excluding_sinking"
            ),
            "annual_noi_excluding_sinking": cash.get(
                "annual_noi_excluding_sinking"
            ),
            "monthly_noi_excluding_sinking": cash.get(
                "monthly_noi_excluding_sinking"
            ),
            "renovation_cost": cash.get("renovation_cost"),
            "monthly_operating_costs_includes_sinking": cash.get(
                "monthly_operating_costs_includes_sinking"
            ),
            "score_cash_flow": round(cf_score, 2),
            "score_net_yield": round(yield_score, 2),
            "score_rental_demand": round(demand_score, 2),
            "score_price_vs_similar": round(price_score, 2),
            "score_mrt_access": round(mrt_score, 2),
            "score_competition": round(comp_score, 2),
            "score_building_quality": round(quality_score, 2),
            "listing_id": listing_id,
            "url": item.get("listing_url", ""),
            "listing_agent": item.get("listing_agent", ""),
            "listing_status": "",
            "live_price": None,
            "listing_verified_at": "",
            "sale_scraped_at": item.get("scraped_at", ""),
            "rent_scraped_at": rent.get("rent_data_as_of", ""),
            "rent_observed_at": rent.get("rent_data_as_of", ""),
            "monthly_rent_legacy_asking": rent_asking,
        }
        _attach_rent_fields(result, rent)
        result.update({
            "canonical_project_id": project,
            "canonical_unit_id": canonical_unit_id,
            "unit_token": unit_token,
            "price_semantic_type": item.get("price_semantic_type", ""),
            "price_semantic_status": item.get("price_semantic_status", ""),
            "price_qualifier": item.get("price_qualifier", ""),
            "raw_price_primary": item.get("raw_price_primary", ""),
            "raw_price_fallback": item.get("raw_price_fallback", ""),
            "raw_price_display": item.get("raw_price_display", ""),
            "price_field_path": item.get("price_field_path", ""),
            "currency": item.get("currency", ""),
            "payment_frequency": item.get("payment_frequency", ""),
            "parser_version": item.get("parser_version", ""),
            "source_payload_hash": item.get("source_payload_hash", ""),
            "source_observed_at": item.get("source_observed_at", ""),
            "area_source_value": item.get("area_source_value"),
            "area_source_unit": item.get("area_source_unit", ""),
            "area_unit_status": item.get("area_unit_status", ""),
            "bedrooms_raw": item.get("bedrooms_raw", ""),
            "bedrooms_status": item.get("bedrooms_status", ""),
            "layout_type": item.get("layout_type", ""),
            "transaction_type": item.get("transaction_type", ""),
            "transaction_type_status": item.get("transaction_type_status", ""),
            "source_project_id": item.get("source_project_id", ""),
            "project_identity_status": item.get("project_identity_status", ""),
            "search_purpose": item.get("search_purpose", "acquisition"),
            "verification_freshness_status": "NOT_CHECKED",
            "evidence_level": "SEARCH_CARD_ONLY",
            "material_review_required": False,
            "material_review_reasons": "",
            "rent_estimate_eligible": bool(rent.get("rent_estimate_eligible")),
            "rent_exclusion_reason": rent.get("rent_exclusion_reason", ""),
            "rent_exclusion_codes": rent.get("rent_exclusion_codes", ""),
            "rent_listing_count": rent_count,
        })
        result.update(_listing_meta_fields(item))
        result.update({
            "credibility_score": None,
            "risk_level": "",
            "risk_reasons": "",
            "risk_evidence": "",
            "comparable_price": None,
            "comparable_psf": None,
            "comparable_count": 0,
            "price_anomaly_pct": None,
            "credibility_eligible": "",
            "requires_manual_verification": "",
            "verification_status": "",
            "verification_source": "",
            "verification_checked_at": "",
            "revised_investment_score": None,
            "adjusted_score": None,
            "net_worth_5y_score": None,
            "cash_flow_v3_score": None,
            "net_yield_v3_score": None,
            "cash_on_cash_score": None,
            "rental_evidence_score": None,
            "stress_resilience_score": None,
            "connectivity_age_score": None,
            "default_shortlist_eligible": "no",
            "price_original": (
                item.get("price_original")
                if item.get("price_original") is not None else price
            ),
            "price_corrected_by_ai": item.get("price_corrected_by_ai") or "no",
            "price_correction_status": item.get("price_correction_status", ""),
            "price_correction_reason": item.get("price_correction_reason", ""),
            "price_correction_verified_at": item.get(
                "price_correction_verified_at", ""
            ),
            "price_correction_evidence_hash": item.get(
                "price_correction_evidence_hash", ""
            ),
        })
        analysis.add_analysis_columns(result, config)
        for field in SCORED_FIELDS:
            result.setdefault(field, "")
        results.append(result)

    for row in unscored:
        analysis.add_analysis_columns(
            row, config, missing_reason=row.get("unscored_reason", "insufficient data"),
        )
        for field in UNSCORED_FIELDS:
            row.setdefault(field, "")

    log.info(
        "Scoring: %s sale listings → %s scored, %s unscored",
        len(all_sale), len(results), len(unscored),
    )
    return results, unscored


# ── Outputs ─────────────────────────────────────────────────────────────────

SCORED_FIELDS = [
    "total_score", "shortlist_eligible", "data_notes",
    "project_name", "address", "state", "area_name", "listing_region", "listing_district",
    "price", "psf", "area_sqft", "bedrooms", "bathrooms", "build_year",
    "property_type", "tenure",
    "monthly_rent", "rent_asking", "rent_basis", "rent_confidence",
    "rent_sample_count", "rent_source", "rent_listing_count",
    "sale_listing_count", "project_listing_count", "project_median_psf",
    "price_comp_median_psf", "price_comp_count",
    "maintenance_psf", "monthly_maintenance", "monthly_repairs", "monthly_vacancy",
    "monthly_tax_insurance", "monthly_agent_fee", "monthly_tenant_placement",
    "down_payment", "loan_amount", "monthly_loan", "monthly_operating_costs",
    "total_monthly_costs", "net_monthly_cash_flow", "monthly_noi",
    "annual_rent", "annual_noi", "gross_yield_pct", "net_yield_pct",
    "cash_on_cash_return_pct", "dscr", "cash_invested",
    "transfer_stamp_duty", "loan_stamp_duty", "spa_legal_fee", "loan_legal_fee",
    "valuation_fee", "misc_acquisition_fees", "total_acquisition_costs",
    "interest_rate_pct", "stress_interest_rate_pct",
    "stress_monthly_loan_repayment", "stress_net_monthly_cash_flow", "stress_dscr",
    "score_cash_flow", "score_net_yield", "score_rental_demand",
    "score_price_vs_similar", "score_mrt_access", "score_competition",
    "score_building_quality",
    "listing_id", "url", "listing_agent", "listing_status", "live_price",
    "listing_verified_at", "sale_scraped_at", "rent_scraped_at",
    analysis.PROMPT_COLUMN, analysis.NET_WORTH_COLUMN,
    "canonical_project_id", "canonical_unit_id", "listing_title",
    "agent_agency", "agent_license", "agent_verified",
    "credibility_score", "risk_level", "risk_reasons", "risk_evidence",
    "comparable_price", "comparable_psf", "comparable_count", "price_anomaly_pct",
    "credibility_eligible", "requires_manual_verification",
    "verification_status", "verification_source", "verification_checked_at",
    "net_worth_monthly", "revised_investment_score", "adjusted_score",
    "net_worth_5y_score", "cash_flow_v3_score", "net_yield_v3_score",
    "cash_on_cash_score", "rental_evidence_score", "stress_resilience_score",
    "connectivity_age_score", "default_shortlist_eligible",
    "price_original", "price_corrected_by_ai",
    "weighted_score", "monthly_sinking_fund", "monthly_operating_costs_excluding_sinking",
    "cash_on_cash_return_pct_legacy", "cash_invested_excluding_renovation",
    "net_monthly_cash_flow_excluding_sinking", "annual_noi_excluding_sinking",
    "monthly_noi_excluding_sinking", "renovation_cost",
    "net_monthly_cash_flow_including_sinking",
    "net_yield_pct_excluding_sinking",
    "monthly_operating_costs_includes_sinking",
    "price_semantic_type", "price_semantic_status", "price_qualifier",
    "raw_price_primary", "raw_price_fallback", "raw_price_display",
    "price_field_path", "currency", "payment_frequency", "parser_version",
    "source_payload_hash", "source_observed_at", "area_source_value",
    "area_source_unit", "area_unit_status", "bedrooms_raw", "bedrooms_status",
    "layout_type", "transaction_type", "transaction_type_status",
    "source_project_id", "project_identity_status", "search_purpose",
    "semantic_price_status", "data_integrity_valid", "opportunity_eligible",
    "price_reference_eligible", "price_evidence_status",
    "price_reference_status", "price_reference_reasons",
    "detail_outcome", "detail_fields_matched",
    "detail_missing_fields", "detail_mismatch_fields",
    "rent_estimate_eligible", "investment_data_eligible",
    "project_rank_eligible", "material_review_required",
    "material_review_reasons", "verification_freshness_status", "evidence_level",
    "eligibility_reasons", "reference_basis", "reference_confidence",
    "reference_evidence_kind", "comparable_price", "comparable_psf",
    "comparable_count", "raw_comparable_count", "retained_comparable_count",
    "same_project_comparable_count", "external_comparable_count",
    "transaction_comparable_count", "indicative_anomaly_pct",
    "small_sample_review_triggered", "cluster_review", "reference_insufficient",
    "reference_status", "comp_unit_ids", "comp_listing_ids",
    "cluster_ratio", "cluster_independent_expected_psf",
    "cluster_segment_median_psf", "cross_bedroom_ratio",
    "cross_bedroom_diagnostic",
    "reference_excluded_ids", "reference_exclusion_reasons",
    "raw_median_asking_rent", "estimated_asking_rent", "estimated_contract_rent",
    "indicative_estimated_contract_rent", "rent_haircut_pct",
    "compatible_rent_count", "independent_rent_count", "rent_psf",
    "area_adjusted_asking_rent", "estimator_disagreement",
    "estimator_disagreement_pct", "rent_exclusion_reason",
    "matched_rent_listing_ids", "matched_rent_unit_ids", "matched_area_min",
    "matched_area_max", "matched_bedrooms", "rent_dispersion",
    "rent_dispersion_basis", "rent_observation_age", "rent_data_as_of",
    "indicative_area_expanded_asking_rent", "indicative_area_expanded_count",
    "indicative_area_expanded_confidence",
    "cross_bedroom_indicative_asking_rent", "cross_bedroom_indicative_count",
    "cross_bedroom_indicative_confidence",
    "cross_bedroom_indicative_rank_eligible", "rent_observed_at",
    "layout_unknown_count", "furnishing_unknown_count",
    "property_type_unknown_count", "layout_assumption_disclosed",
    "sale_observation_age_days", "rent_observation_age_days",
    "detail_observation_age_days", "sale_rent_observation_gap_days",
    "proposed_price", "proposed_price_status", "proposed_price_validation_reason",
    "proposed_price_source", "proposed_price_evidence",
    "monthly_contract_rent", "expected_collected_rent",
    "monthly_repairs_reserve", "monthly_other_operating_costs",
    "monthly_mortgage_payment", "average_monthly_principal_5y",
    "average_monthly_interest_5y", "average_monthly_rental_tax_5y",
    "recurring_after_tax_cash_flow", "acquisition_costs",
    "renovation_furnishing_costs",
    "total_initial_cash_invested_including_renovation",
    "monthly_acquisition_renovation_allocation",
    "average_monthly_wealth_creation_5y", "cumulative_wealth_creation_5y",
    "outstanding_loan_after_5y", "wealth_creation_reconciliation_residual",
    "stress_after_tax_cash_flow", "tax_model", "financial_model_version",
    "legacy_net_worth_monthly", "net_worth_unrounded_monthly",
    "default_shortlist_reason", "capital_efficiency_5y",
    "price_correction_status", "price_correction_reason",
    "price_correction_verified_at", "price_correction_evidence_hash",
]

UNSCORED_FIELDS = [
    "unscored_reason", "project_name", "address", "state", "area_name",
    "listing_region", "listing_district", "price", "psf", "area_sqft",
    "bedrooms", "bathrooms", "build_year", "property_type", "tenure",
    "listing_id", "url", "listing_agent", "sale_scraped_at",
    analysis.PROMPT_COLUMN, analysis.NET_WORTH_COLUMN,
    "canonical_project_id", "canonical_unit_id", "listing_title",
    "credibility_score", "risk_level", "risk_reasons", "risk_evidence",
    "comparable_price", "comparable_psf", "comparable_count", "price_anomaly_pct",
    "credibility_eligible", "requires_manual_verification",
    "verification_status", "verification_source", "verification_checked_at",
    "default_shortlist_eligible",
    "price_semantic_type", "price_semantic_status", "price_qualifier",
    "raw_price_primary", "raw_price_fallback", "raw_price_display",
    "price_field_path", "parser_version", "source_payload_hash",
    "source_observed_at", "area_source_value", "area_source_unit",
    "area_unit_status", "bedrooms_raw", "bedrooms_status", "transaction_type",
    "transaction_type_status", "source_project_id", "layout_type",
    "rent_confidence", "rent_basis", "rent_estimate_eligible",
    "rent_exclusion_reason", "compatible_rent_count", "independent_rent_count",
    "raw_median_asking_rent", "estimated_contract_rent", "rent_haircut_pct",
    "matched_rent_listing_ids", "matched_rent_unit_ids", "matched_area_min",
    "matched_area_max", "matched_bedrooms", "rent_dispersion",
    "rent_observation_age", "rent_data_as_of", "rent_observed_at",
    "layout_unknown_count", "furnishing_unknown_count",
    "property_type_unknown_count", "layout_assumption_disclosed",
    "semantic_price_status", "data_integrity_valid", "opportunity_eligible",
    "price_reference_eligible", "price_evidence_status",
    "investment_data_eligible", "project_rank_eligible",
    "material_review_required", "material_review_reasons",
    "verification_freshness_status", "evidence_level", "eligibility_reasons",
    "reference_basis", "reference_confidence", "reference_insufficient",
    "cluster_review", "small_sample_review_triggered",
]

SCORED_FIELDS = list(dict.fromkeys(SCORED_FIELDS))
UNSCORED_FIELDS = list(dict.fromkeys(UNSCORED_FIELDS))
DATA_INTEGRITY_FIELDS = list(evidence_mod.audit_fields({}).keys()) + [
    "raw_payload_json", "rejection_reason",
]

OPPORTUNITY_FIELDS = [
    "listing_id", "project_name", "address", "state", "area_name",
    "canonical_project_id", "canonical_unit_id", "price", "psf", "area_sqft",
    "bedrooms", "bathrooms", "property_type", "layout_type", "tenure",
    "semantic_price_status", "price_semantic_type", "project_identity_status",
    "opportunity_eligible", "price_reference_eligible",
    "rent_estimate_eligible", "investment_data_eligible",
    "project_rank_eligible", "material_review_required",
    "eligibility_reasons", "risk_level", "risk_reasons", "credibility_score",
    "rent_confidence", "compatible_rent_count", "independent_rent_count",
    "raw_median_asking_rent", "estimated_contract_rent",
    "gross_yield_pct", "net_worth_monthly", "listing_status", "url",
    "sale_scraped_at", "rent_scraped_at", "unscored_reason",
]


def write_csv(results: list[dict], output_path: Path, fieldnames: list[str]) -> None:
    def safe(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        if value.startswith(("=", "+", "@", "\t", "\r")):
            return "'" + value
        if value.startswith("-"):
            try:
                float(value)
            except (TypeError, ValueError):
                return "'" + value
        return value

    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(
            [{field: safe(row.get(field)) for field in fieldnames} for row in results]
        )
    log.info("Wrote %s rows to %s", len(results), output_path)


def _workbook_audit_preview(
    rows: list[dict[str, Any]], limit: int = 5000,
) -> list[dict[str, Any]]:
    """Most relevant audit rows for the workbook; full data stays in CSV."""
    risk_order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "": 4}
    ordered = sorted(
        rows,
        key=lambda row: (
            0 if str(row.get("material_review_required")).lower() in {"true", "yes", "1"} else 1,
            risk_order.get(str(row.get("risk_level") or "").upper(), 4),
            0 if str(row.get("investment_data_eligible")).lower() in {"false", "no", "0"} else 1,
            str(row.get("listing_id") or ""),
        ),
    )
    return ordered[:limit]


def write_rent_listings_csv(db_path: str, output_path: Path) -> int:
    if not Path(db_path).exists():
        log.warning("Rent cache DB not found: %s", db_path)
        return 0
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(row) for row in conn.execute(
            "SELECT a.canonical_project_id, a.project_name, a.match_status, "
            "o.listing_id, o.project_title, o.rent, o.bedrooms, o.bathrooms, "
            "o.area_sqft, o.address, o.district, o.region, o.url, "
            "o.source_query, o.observed_at, o.whole_unit_status, "
            "o.rental_frequency, o.canonical_rent_unit_id, o.property_type, "
            "o.layout_type, o.price_semantic_type, o.price_semantic_status, "
            "o.payment_frequency, o.raw_price_primary, o.raw_price_display, "
            "o.area_unit_status, o.furnishing_status, o.agent_identifier, "
            "o.photo_hash, o.evidence_status, o.source_evidence "
            "FROM rent_observations o "
            "JOIN rent_listing_projects a ON a.listing_id = o.listing_id "
            "ORDER BY a.canonical_project_id, a.project_name, o.bedrooms, o.rent"
        ).fetchall()]
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    fieldnames = [
        "canonical_project_id", "project_name", "match_status", "listing_id",
        "project_title", "rent", "bedrooms", "bathrooms", "area_sqft",
        "address", "district", "region", "url", "source_query", "observed_at",
        "whole_unit_status", "rental_frequency", "canonical_rent_unit_id",
        "property_type", "layout_type", "price_semantic_type",
        "price_semantic_status", "payment_frequency", "raw_price_primary",
        "raw_price_display", "area_unit_status", "furnishing_status",
        "agent_identifier", "photo_hash", "evidence_status", "source_evidence",
    ]
    write_csv(rows, output_path, fieldnames)
    return len(rows)


def write_area_progress_csv(
    state_db: str, rent_cache_db: str, cities_path: str,
    district_map: Mapping[str, str] | None = None,
    *, output_path: Path | None = None,
) -> None:
    """Write state-qualified area progress, codes and listing counts."""
    with open(cities_path, encoding="utf-8") as handle:
        cities = json.load(handle)

    conn = sqlite3.connect(state_db)
    scrape_state: dict[tuple[str, str], dict] = {}
    try:
        for row in conn.execute(
            "SELECT state, area_name, completed, last_page, total_pages, scraped_at, "
            "coverage_status, expected_pages, pages_fetched, reported_result_count, "
            "parsed_count, rejected_count_json, search_param_hash, observation_at "
            "FROM scrape_state WHERE listing_type = 'sale'"
        ):
            scrape_state[(row[0], row[1])] = {
                "completed": bool(row[2]), "last_page": row[3],
                "total_pages": row[4], "scraped_at": row[5] or "",
                "coverage_status": row[6] or "",
                "expected_pages": row[7] or 0,
                "pages_fetched": row[8] or 0,
                "reported_result_count": row[9] or 0,
                "parsed_count": row[10] or 0,
                "rejected_count_json": row[11] or "{}",
                "search_param_hash": row[12] or "",
                "observation_at": row[13] or "",
            }
        sale_counts = {
            (row[0], row[1]): row[2]
            for row in conn.execute(
                "SELECT state, area_name, COUNT(*) FROM sale_listings GROUP BY state, area_name"
            )
        }
    finally:
        conn.close()

    rent_count = 0
    rent_projects = 0
    if Path(rent_cache_db).exists():
        rconn = sqlite3.connect(rent_cache_db)
        try:
            rent_count = rconn.execute(
                "SELECT COUNT(*) FROM rent_project_listings"
            ).fetchone()[0]
            rent_projects = rconn.execute(
                "SELECT COUNT(*) FROM rent_project_stats WHERE listing_count > 0"
            ).fetchone()[0]
        except sqlite3.OperationalError:
            pass
        finally:
            rconn.close()

    rows = []
    for state, areas in cities.items():
        for area in areas:
            key = pgb.area_key(state, area)
            code = (district_map or {}).get(key) or ""
            state_info = scrape_state.get((state, area), {})
            rows.append({
                "area_name": area,
                "state": state,
                "district_code": code if code else "(keyword)",
                "qualified_sale_listings": sale_counts.get((state, area), 0),
                "completed": "yes" if state_info.get("completed") else "no",
                "last_page": state_info.get("last_page", ""),
                "total_pages": state_info.get("total_pages", ""),
                "scraped_at": state_info.get("scraped_at", ""),
                "coverage_status": state_info.get("coverage_status", ""),
                "expected_pages": state_info.get("expected_pages", ""),
                "pages_fetched": state_info.get("pages_fetched", ""),
                "reported_result_count": state_info.get("reported_result_count", ""),
                "parsed_count": state_info.get("parsed_count", ""),
                "rejected_count_json": state_info.get("rejected_count_json", "{}"),
                "search_param_hash": state_info.get("search_param_hash", ""),
                "observation_at": state_info.get("observation_at", ""),
            })

    fieldnames = [
        "area_name", "state", "district_code", "qualified_sale_listings",
        "completed", "last_page", "total_pages", "scraped_at",
        "coverage_status", "expected_pages", "pages_fetched",
        "reported_result_count", "parsed_count", "rejected_count_json",
        "search_param_hash", "observation_at",
    ]
    destination = Path(output_path) if output_path else AREA_PROGRESS_CSV
    destination.parent.mkdir(parents=True, exist_ok=True)
    with open(destination, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    log.info("Wrote %s areas to %s", len(rows), destination)
    log.info("  Total sale listings: %s", sum(sale_counts.values()))
    log.info("  Total clean rent listings: %s across %s projects", rent_count, rent_projects)


def write_run_metadata(
    config: dict, scored: list[dict], unscored: list[dict],
    shortlist: list[dict] | None = None,
    v3_result: dict | None = None,
    *, state_db: str | None = None, rent_db: str | None = None,
    history_db: str | None = None,
    output_path: Path | None = None,
    request_budget: RequestBudget | None = None,
    phase_requests: Mapping[str, Any] | None = None,
    release_status: str = "FULL_REFRESH_PARTIAL",
    portal_access: dict | None = None,
) -> None:
    def _range(values: list[str]) -> dict:
        clean = sorted(value for value in values if value)
        return {"min": clean[0] if clean else "", "max": clean[-1] if clean else ""}

    all_metric_rows = scored + unscored
    sale_range = _range([
        str(row.get("sale_scraped_at") or row.get("source_observed_at") or "")
        for row in all_metric_rows
    ])
    rent_range = _range([
        str(
            row.get("rent_observed_at") or row.get("rent_scraped_at")
            or row.get("rent_data_as_of") or ""
        )
        for row in all_metric_rows
    ])
    with open(CITIES_FILE, encoding="utf-8") as handle:
        cities = json.load(handle)
    defined_areas = sum(len(areas) for areas in cities.values())
    conn = sqlite3.connect(str(state_db or STATE_DB))
    try:
        areas_with_sale_data = conn.execute(
            "SELECT COUNT(*) FROM (SELECT DISTINCT state, area_name FROM sale_listings)"
        ).fetchone()[0]
        sale_rows = conn.execute("SELECT COUNT(*) FROM sale_listings").fetchone()[0]
    finally:
        conn.close()
    rent_conn = sqlite3.connect(str(rent_db or RENT_CACHE_DB))
    try:
        rent_rows = rent_conn.execute(
            "SELECT COUNT(*) FROM rent_project_listings"
        ).fetchone()[0]
        rent_projects_with_data = rent_conn.execute(
            "SELECT COUNT(*) FROM rent_project_stats WHERE listing_count > 0"
        ).fetchone()[0]
        if not rent_range["max"]:
            observed = rent_conn.execute(
                "SELECT MAX(observed_at) FROM rent_observations"
            ).fetchone()[0]
            if observed:
                rent_range = {"min": observed, "max": observed}
    except sqlite3.OperationalError:
        rent_rows = rent_projects_with_data = 0
    finally:
        rent_conn.close()
    status_counts: dict[str, int] = {}
    for row in scored:
        status = row.get("listing_status")
        if status:
            status_counts[status] = status_counts.get(status, 0) + 1
    shortlist = shortlist or []
    v3_result = v3_result or {}
    metadata = {
        "generated_at": utc_now_iso(),
        "scored_listings": len(scored),
        "unscored_listings": len(unscored),
        "shortlist_eligible": sum(1 for row in scored if row.get("shortlist_eligible") == "yes"),
        "default_shortlist_eligible": sum(
            1 for row in scored if row.get("default_shortlist_eligible") == "yes"
        ),
        "sale_scraped_at": sale_range,
        "rent_scraped_at": rent_range,
        "sale_data_age_days": _age_days(sale_range["max"]),
        "rent_data_age_days": _age_days(rent_range["max"]),
        "sale_listings_in_db": sale_rows,
        "areas_defined": defined_areas,
        "areas_with_sale_data": areas_with_sale_data,
        "rent_listings_in_cache": rent_rows,
        "rent_projects_with_data": rent_projects_with_data,
        "live_verification": status_counts,
        "v3": {
            "run_id": v3_result.get("run_id"),
            "snapshot_date": v3_result.get("snapshot_date"),
            "credibility_eligible": sum(
                1 for row in scored + unscored if row.get("credibility_eligible") == "yes"
            ),
            "risk_levels": {
                level: sum(
                    1 for row in scored + unscored if row.get("risk_level") == level
                )
                for level in ("LOW", "MEDIUM", "HIGH", "CRITICAL")
            },
            "detail_counts": v3_result.get("detail_counts", {}),
            "suspicious_rows": len(v3_result.get("suspicious_rows") or []),
            "project_rows": len(v3_result.get("project_rows") or []),
            "project_ranked": v3_result.get("project_ranked", 0),
            "project_provisional": v3_result.get("project_provisional", 0),
            "segment_ranked": v3_result.get("segment_ranked", 0),
            "evidence_coverage": v3_result.get("evidence_coverage"),
            "qualifying_history_observation": v3_result.get(
                "qualifying_history_observation"
            ),
            "configuration_hash": v3_result.get("configuration_hash"),
            "accepted_price_corrections": v3_result.get(
                "accepted_price_corrections", 0
            ),
            "evidence_states": {
                "data_integrity_valid": sum(
                    1 for row in scored + unscored if row.get("data_integrity_valid")
                ),
                "opportunity_eligible": sum(
                    1 for row in scored + unscored if row.get("opportunity_eligible")
                ),
                "price_reference_eligible": sum(
                    1 for row in scored + unscored if row.get("price_reference_eligible")
                ),
                "rent_estimate_eligible": sum(
                    1 for row in scored + unscored if row.get("rent_estimate_eligible")
                ),
                "investment_data_eligible": sum(
                    1 for row in scored + unscored if row.get("investment_data_eligible")
                ),
                "project_rank_eligible": sum(
                    1 for row in scored + unscored if row.get("project_rank_eligible")
                ),
                "material_review_required": sum(
                    1 for row in scored + unscored if row.get("material_review_required")
                ),
            },
            "history_database": str(
                history_db
                or PROJECT_ROOT / config.get("history", {}).get(
                    "database", "market_history.db",
                )
            ),
        },
        "analysis_columns": {
            "prompt": analysis.PROMPT_COLUMN,
            "net_worth": analysis.NET_WORTH_COLUMN,
            "net_worth_5y_assumptions": config.get("net_worth_5y", {}),
        },
        "warnings": [],
        "shortlist": {
            "count": len(shortlist),
            "live_verified": bool(shortlist) and all(
                row.get("listing_status") == "active" for row in shortlist
            ),
            "listing_ids": [row.get("listing_id") for row in shortlist],
        },
        "market_data": config.get("market", {}),
        "assumptions": {
            "loan": config.get("loan", {}),
            "costs": config.get("costs", {}),
            "acquisition": config.get("acquisition", {}),
            "net_worth_5y": config.get("net_worth_5y", {}),
            "rent": config.get("rent", {}),
            "shortlist": config.get("shortlist", {}),
            "scoring": config.get("scoring", {}),
            "ranking": config.get("ranking", {}),
            "credibility": config.get("credibility", {}),
            "project_ranking": config.get("project_ranking", {}),
            "verification": config.get("verification", {}),
            "market_reference": config.get("market_reference", {}),
            "data_quality": config.get("data_quality", {}),
            "rent_matching": config.get("rent_matching", {}),
        },
        "request_budget": (
            {
                "max_requests": request_budget.max_requests,
                "requests": request_budget.requests,
                "successes": request_budget.successes,
                "by_phase": dict(phase_requests or {}),
            }
            if request_budget is not None
            else None
        ),
    }

    # v3.1.2: a single max-timestamp age hid the fact that most sales were
    # stale and every rent observation was legacy-unverified.  Replace those
    # two scalars with distributions plus usable-evidence counts.
    now_dt = datetime.now(timezone.utc)

    def _freshness_bucket(age: float | None) -> str:
        if age is None:
            return "unknown_or_future"
        if age <= 7:
            return "0-7d"
        if age <= 30:
            return "8-30d"
        if age <= 90:
            return "31-90d"
        if age <= 180:
            return "91-180d"
        if age <= 365:
            return "181-365d"
        return "over_365d"

    sale_ages = [
        evidence_mod.age_days(
            str(row.get("sale_scraped_at") or row.get("source_observed_at") or ""),
            now=now_dt,
        )
        for row in all_metric_rows
    ]
    max_sale_age = float(config.get("data_quality", {}).get("max_sale_age_days", 30))
    max_rent_age = float(config.get("data_quality", {}).get("max_rent_age_days", 30))
    fresh_integrity_rows = [
        row for row, age in zip(all_metric_rows, sale_ages)
        if bool(row.get("data_integrity_valid"))
        and age is not None and age <= max_sale_age
    ]
    detail_fresh_rows = [
        row for row in all_metric_rows
        if bool(row.get("detail_fields_matched"))
        and str(row.get("verification_freshness_status") or "").upper() == "ACTIVE"
    ]
    rent_rows_for_freshness: list[sqlite3.Row] = []
    try:
        rent_conn_fresh = sqlite3.connect(str(rent_db or RENT_CACHE_DB))
        rent_conn_fresh.row_factory = sqlite3.Row
        try:
            rent_rows_for_freshness = rent_conn_fresh.execute(
                "SELECT observed_at, evidence_status, source_evidence, "
                "price_semantic_status, whole_unit_status, rental_frequency, "
                "rental_term_status, area_unit_status, identity_ambiguous "
                "FROM rent_observations"
            ).fetchall()
        finally:
            rent_conn_fresh.close()
    except sqlite3.Error:
        rent_rows_for_freshness = []
    rent_ages = [
        evidence_mod.age_days(row["observed_at"], now=now_dt)
        for row in rent_rows_for_freshness
    ]
    legacy_rent = sum(
        1 for row in rent_rows_for_freshness
        if str(row["evidence_status"] or "").lower().startswith("legacy")
        or "legacy" in str(row["source_evidence"] or "").lower()
    )
    fresh_supported_rent = sum(
        1 for row, age in zip(rent_rows_for_freshness, rent_ages)
        if age is not None and age <= max_rent_age
        and not str(row["evidence_status"] or "").lower().startswith("legacy")
        and "legacy" not in str(row["source_evidence"] or "").lower()
        and str(row["price_semantic_status"] or "").upper() == "SUPPORTED"
        and str(row["whole_unit_status"] or "").lower() == "whole"
        and str(row["rental_frequency"] or "").lower() == "monthly"
        and str(row["rental_term_status"] or "").lower()
        not in {"", "unknown", "short_term", "short-term"}
        and str(row["area_unit_status"] or "").lower()
        in {"sqft", "sqm_converted", "converted_sqm"}
        and str(row["identity_ambiguous"] or "0") not in {"1", "true", "True"}
    )
    metadata["freshness"] = {
        "as_of": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sale": {
            "raw_observation_age_days_distribution": dict(
                sorted(Counter(_freshness_bucket(age) for age in sale_ages).items())
            ),
            "raw_observation_count": len(all_metric_rows),
            "fresh_data_integrity_valid_sale_observations": len(fresh_integrity_rows),
            "fresh_data_integrity_valid_sale_units": len({
                str(row.get("canonical_unit_id") or row.get("listing_id"))
                for row in fresh_integrity_rows
            }),
            "freshness_limit_days": max_sale_age,
        },
        "rent": {
            "raw_observation_age_days_distribution": dict(
                sorted(Counter(_freshness_bucket(age) for age in rent_ages).items())
            ),
            "raw_observation_count": len(rent_rows_for_freshness),
            "fresh_supported_rental_observations": fresh_supported_rent,
            "legacy_unverified_rental_observations": legacy_rent,
            "freshness_limit_days": max_rent_age,
        },
        "detail": {
            "fully_matched_fresh_detail_evidence_observations": len(detail_fresh_rows),
            "fully_matched_fresh_detail_evidence_units": len({
                str(row.get("canonical_unit_id") or row.get("listing_id"))
                for row in detail_fresh_rows
            }),
        },
        "qualified_financial_rows": sum(
            1 for row in all_metric_rows if bool(row.get("investment_data_eligible"))
        ),
        "rows_with_gross_yield_financials": sum(
            1 for row in all_metric_rows
            if row.get("gross_yield_pct") not in (None, "")
        ),
        "reference_coverage_by_source_population": (
            (v3_result or {}).get("reference_source_summary") or {}
        ),
    }
    metadata["coverage_scope"] = (v3_result or {}).get("coverage_scope") or {}
    metadata["evidence_completeness"] = (v3_result or {}).get("evidence_completeness")
    # Three independent release dimensions.  Collection completion is the
    # release gate; evidence adequacy and investment attractiveness are
    # reported separately and must not manufacture (or block) completion.
    metadata["collection_completion"] = (
        (v3_result or {}).get("collection_completion") or {}
    )
    metadata["evidence_adequacy"] = (
        (v3_result or {}).get("evidence_adequacy") or {}
    )
    metadata["investment_attractiveness"] = {
        "qualified_shortlist_properties": len(shortlist),
        "qualified_project_rows": len(
            (v3_result or {}).get("qualified_project_rows") or []
        ),
        "ranked_projects": (v3_result or {}).get("project_ranked", 0),
        "data_qualified_unattractive_projects": sum(
            1 for row in (v3_result or {}).get("project_rows") or []
            if row.get("Ranking Category") == "DATA_QUALIFIED_UNATTRACTIVE"
        ),
        "investment_data_eligible_rows": sum(
            1 for row in scored + unscored
            if row.get("investment_data_eligible")
        ),
    }
    metadata["suspicious_classes"] = (
        (v3_result or {}).get("suspicious_class_counts") or {}
    )
    metadata["suspicious_categories_multilabel"] = (
        (v3_result or {}).get("suspicious_category_counts") or {}
    )
    metadata["release_status"] = release_status
    metadata["portal_access"] = portal_access or {
        "status": "NOT_APPLICABLE_OFFLINE_RESCORE",
        "tripped": False,
    }
    metadata["research_queue"] = {
        "rows": len((v3_result or {}).get("research_queue_rows") or []),
        "targeted_plan_rows": len(
            (v3_result or {}).get("targeted_collection_plan_rows") or []
        ),
        "record_type": "RESEARCH_PRIORITY_DIAGNOSTIC_NOT_INVESTMENT_RANKING",
        "qualified_projects": len(
            (v3_result or {}).get("qualified_project_rows") or []
        ),
        "qualified_properties": len(shortlist),
        "evidence_recovery": (v3_result or {}).get("evidence_recovery_summary") or {},
    }
    if (v3_result or {}).get("targeted_collection") is not None:
        metadata["targeted_collection"] = (
            (v3_result or {}).get("targeted_collection") or {}
        )
    metadata["evidence_recovery"] = (
        (v3_result or {}).get("evidence_recovery_summary") or {}
    )
    metadata["qualified_outputs"] = {
        "best_projects_qualified_rows": len(
            (v3_result or {}).get("qualified_project_rows") or []
        ),
        "qualified_properties_rows": len(shortlist),
        "qualified_property_definition": (
            "default_shortlist_eligible=yes / investment_data_eligible and "
            "all existing evidence gates passed"
        ),
    }
    # The old max-timestamp scalars were misleading; freshness is now only
    # reported through the distribution/usable-evidence block above.
    metadata.pop("sale_data_age_days", None)
    metadata.pop("rent_data_age_days", None)

    sale_over_limit = sum(
        1 for age in sale_ages
        if age is None or age > max_sale_age
    )
    if sale_over_limit:
        metadata["warnings"].append(
            f"{sale_over_limit}/{len(sale_ages)} raw sale observations are older "
            f"than {max_sale_age:g} days (or have an unknown timestamp); the "
            "distribution is in freshness.sale."
        )
    if legacy_rent and not fresh_supported_rent:
        metadata["warnings"].append(
            f"{legacy_rent}/{len(rent_rows_for_freshness)} rent observations are "
            "legacy-unverified and zero are fresh supported evidence; a refresh "
            "is required."
        )
    if areas_with_sale_data < defined_areas:
        metadata["warnings"].append(
            f"Only {areas_with_sale_data}/{defined_areas} state-qualified areas "
            "have sale data; run a full scrape to fill the gaps."
        )
    if shortlist and not metadata["shortlist"]["live_verified"]:
        metadata["warnings"].append(
            "Top shortlist has not been live-verified; use --verify-shortlist "
            "before contacting agents."
        )
    if not shortlist:
        metadata["warnings"].append(
            "No live-active, credible, positive-net-worth default shortlist candidates "
            "were found. Review suspicious/audit outputs and consider deeper verification."
        )
    if v3_result and not v3_result.get("project_ranked"):
        metadata["warnings"].append(
            "No project met the v3.1 evidence-qualified segment thresholds. "
            "This can be the correct result for a stale or incomplete snapshot; "
            "do not relax data-quality gates merely to populate a ranking."
        )
    elif v3_result:
        metadata["warnings"].append(
            "Project ranking confidence reflects qualifying independent monthly "
            "observations (3 minimum, 6+ for stronger confidence)."
        )
    destination = Path(output_path) if output_path else RUN_METADATA_JSON
    destination.parent.mkdir(parents=True, exist_ok=True)
    with open(destination, "w", encoding="utf-8") as handle:
        json.dump(metadata, handle, indent=2, default=str)
    for warning in metadata["warnings"]:
        log.warning(warning)
    log.info("Wrote run metadata to %s", destination)


def print_summary(scored: list[dict], shortlist: list[dict], unscored: list[dict]) -> None:
    print(f"\n{'=' * 78}")
    print("  RENTAL YIELD SHORTLIST — SUMMARY")
    print(f"{'=' * 78}")
    print(f"  Scored listings:         {len(scored):,}")
    print(f"  Unscored (no clean rent):{len(unscored):,}")
    print(f"  Shortlist eligible:      {sum(1 for r in scored if r['shortlist_eligible'] == 'yes'):,}")
    print(f"  v3 default eligible:     {sum(1 for r in scored if r.get('default_shortlist_eligible') == 'yes'):,}")
    print(f"  Positive cash flow:      {sum(1 for r in scored if r['net_monthly_cash_flow'] > 0):,}")
    sale_dates = sorted(str(row.get("sale_scraped_at") or "") for row in scored if row.get("sale_scraped_at"))
    rent_dates = sorted(str(row.get("rent_scraped_at") or "") for row in scored if row.get("rent_scraped_at"))
    if sale_dates:
        print(f"  Sale snapshot:           {sale_dates[0]} → {sale_dates[-1]}")
    if rent_dates:
        print(f"  Rent snapshot:           {rent_dates[0]} → {rent_dates[-1]}")
    print(f"\n{'─' * 78}")
    print("  TOP SHORTLIST")
    print(f"{'─' * 78}")
    print(f"  {'#':>3}  {'Adj':>5}  {'Cred':>4}  {'Project':<28}  {'Price':>9}  {'Rent':>7}  "
          f"{'Cash Flow':>9}  {'Net Yield':>8}  {'Conf':<6}")
    for idx, row in enumerate(shortlist, 1):
        cf = row.get("net_monthly_cash_flow") or 0
        print(
            f"  {idx:>3}  {row.get('adjusted_score', 0):>5.1f}  "
            f"{row.get('credibility_score', 0):>4.0f}  {row['project_name'][:28]:<28}  "
            f"RM{row['price']:>7,.0f}  RM{row['monthly_rent']:>5,.0f}  "
            f"{'+' if cf >= 0 else '-'}RM{abs(cf):>4,.0f}  "
            f"{row['net_yield_pct']:>7.2f}%  {row['rent_confidence'][:6]:<6}"
        )
    print(f"{'─' * 78}")


def collection_release_status(
    *, execution_mode: str, rescore_only: bool = False,
    targeted_mode: bool = False, access_restricted: bool = False,
    detail_access_restricted: bool = False,
    collection_completion: Mapping[str, Any] | None = None,
) -> str:
    """Release status from collection completion alone.

    Evidence adequacy and investment attractiveness are reported separately
    in run_metadata and are never prerequisites for a completed collection.
    """
    if (
        str(execution_mode).upper() == "FULL_REFRESH"
        and not rescore_only
        and not targeted_mode
        and not access_restricted
        and not detail_access_restricted
        and bool((collection_completion or {}).get("complete"))
    ):
        return "FULL_REFRESH_COMPLETED"
    return "FULL_REFRESH_PARTIAL"


# ── Main pipeline ───────────────────────────────────────────────────────────

def run_scraper(
    resume: bool = False, dry_run: bool = False,
    max_areas: int | None = None, proxy_url: str | None = None,
    target_area: str | None = None, skip_sale: bool = False,
    rescore_only: bool = False, refresh_rent: bool = False,
    verify_shortlist: bool = False,
    scrape_reference: bool = False,
    pilot: bool = False,
    state_db: str | None = None,
    rent_db: str | None = None,
    history_db: str | None = None,
    output_dir: str | None = None,
    request_budget: int | None = None,
    max_sale_pages_per_area: int | None = None,
    reference_max_pages: int | None = None,
    max_rent_projects: int | None = None,
    execute_targeted_plan: str | None = None,
    targeted_plan_limit: int | None = None,
    disable_ai: bool = False,
    browser_fetch: bool = False,
) -> None:
    config = load_config()
    if disable_ai:
        config = copy.deepcopy(config)
        config.setdefault("verification", {}).setdefault("ai", {})[
            "enabled"
        ] = False
        config["verification"]["ai"]["max_calls_per_run"] = 0
        config["verification"]["ai"]["max_candidates_per_run"] = 0
    if (
        max_sale_pages_per_area is not None
        or reference_max_pages is not None
        or max_rent_projects is not None
    ):
        config = copy.deepcopy(config)
        if max_sale_pages_per_area is not None:
            config.setdefault("scraper", {})[
                "max_sale_pages_per_area"
            ] = int(max_sale_pages_per_area)
        if reference_max_pages is not None:
            config.setdefault("market_reference", {})[
                "max_pages_per_area"
            ] = int(reference_max_pages)
        if max_rent_projects is not None:
            config.setdefault("scraper", {})[
                "max_rent_projects"
            ] = int(max_rent_projects)
    # Contradictory execution modes are rejected before any network client is
    # created.  --verify-shortlist explicitly remains available with
    # --rescore-only as the opt-in network verification path.
    if rescore_only and (refresh_rent or scrape_reference):
        raise ValueError(
            "--rescore-only is offline and incompatible with --refresh-rent "
            "or --scrape-reference"
        )
    if rescore_only and pilot:
        raise ValueError("--rescore-only is incompatible with --pilot")
    if dry_run and (refresh_rent or scrape_reference or verify_shortlist):
        raise ValueError(
            "--dry-run only discovers district codes and cannot be combined "
            "with rent/reference/verification collection flags"
        )
    if max_areas is not None and int(max_areas) <= 0:
        raise ValueError("--max-areas must be a positive integer")
    targeted_mode = execute_targeted_plan is not None
    if targeted_mode:
        if rescore_only or dry_run or pilot or skip_sale or refresh_rent or \
                scrape_reference or verify_shortlist or target_area or max_areas or \
                max_sale_pages_per_area or reference_max_pages or max_rent_projects:
            raise ValueError(
                "--execute-targeted-plan is a standalone targeted collection "
                "mode and cannot be combined with full-market, offline or "
                "verification-only options"
            )
        if request_budget is None or int(request_budget) <= 0:
            raise ValueError(
                "--execute-targeted-plan requires a positive --request-budget"
            )
        if targeted_plan_limit is not None and int(targeted_plan_limit) <= 0:
            raise ValueError("--targeted-plan-limit must be positive")

    if pilot:
        config = copy.deepcopy(config)
        pilot_root = PROJECT_ROOT / "pilot"
        state_db = state_db or str(pilot_root / "scrape_state.db")
        rent_db = rent_db or str(pilot_root / "rent_cache.db")
        history_db = history_db or str(pilot_root / "market_history.db")
        output_dir = output_dir or str(pilot_root / "output")
        if max_areas is None:
            max_areas = int(config.get("pilot", {}).get("max_areas", 3))
        if request_budget is None:
            configured = config.get("pilot", {}).get("request_budget")
            if configured is None or int(configured) <= 0:
                raise ValueError(
                    "pilot mode requires an explicit positive request budget "
                    "(--request-budget or pilot.request_budget)"
                )
            request_budget = int(configured)
        # Paid AI verification is disabled for the initial isolated pilot.
        config.setdefault("verification", {}).setdefault("ai", {})[
            "enabled"
        ] = False
        pilot_cfg = config.get("pilot", {})
        detail_budget = int(pilot_cfg.get("detail_budget", 0) or 0)
        if detail_budget > 0:
            config["verification"].setdefault("detail", {})[
                "max_total_checks"
            ] = min(
                int(config["verification"]["detail"].get("max_total_checks", detail_budget)),
                detail_budget,
            )
            config.setdefault("shortlist", {})["max_verification_checks"] = min(
                int(config["shortlist"].get("max_verification_checks", detail_budget)),
                detail_budget,
            )
    state_db = state_db or str(STATE_DB)
    rent_db = rent_db or str(RENT_CACHE_DB)
    history_db = history_db or str(
        PROJECT_ROOT / config.get("history", {}).get(
            "database", "market_history.db",
        )
    )
    output_dir = output_dir or str(OUTPUT_DIR)
    output_path = Path(output_dir)
    if targeted_mode:
        # Targeted collection is deterministic acquisition only; no paid AI
        # may be called even if a key is configured in the environment.
        config = copy.deepcopy(config)
        config.setdefault("verification", {}).setdefault("ai", {})[
            "enabled"
        ] = False
        config["verification"]["ai"]["max_calls_per_run"] = 0
        config["verification"]["ai"]["max_candidates_per_run"] = 0
    for database_path in (state_db, rent_db, history_db):
        Path(database_path).parent.mkdir(parents=True, exist_ok=True)
    output_path.mkdir(parents=True, exist_ok=True)

    def output(name: str) -> Path:
        return output_path / name

    budget: RequestBudget | None = None
    if request_budget is not None:
        budget = RequestBudget(int(request_budget))
    elif config.get("scraper", {}).get("max_requests_per_run"):
        budget = RequestBudget(
            int(config.get("scraper", {}).get("max_requests_per_run"))
        )
    scraper: cloudscraper.CloudScraper | None = None
    district_map: dict[str, str] = {}
    city_codes: dict[str, str] = {}
    breaker_cfg = config.get("scraper", {}).get(
        "portal_access_circuit_breaker", {}
    ) or {}
    portal_breaker = portal_access.PortalAccessBreaker(
        int(breaker_cfg.get("consecutive_403_threshold", 3)),
        breaker_cfg.get("status_codes") or [403],
    )

    if not rescore_only or verify_shortlist:
        if browser_fetch:
            # The normal HTTP client can be challenged by the portal even
            # when the same public page opens in Chrome on the same machine.
            # This optional adapter uses a normal visible Chrome window.
            from browser_fetcher import BrowserFetcher
            scraper = BrowserFetcher()
            log.info("Using headful Chrome browser fetcher")
        else:
            scraper = cloudscraper.create_scraper(
                browser={"browser": "chrome", "platform": "darwin", "desktop": True},
            )
        agents = config.get("user_agents") or []
        if agents and hasattr(scraper, "headers"):
            try:
                import random
                scraper.headers["User-Agent"] = str(random.choice(list(agents)))
            except Exception:
                pass
        if proxy_url:
            log.info("Using proxy: %s", proxy_url)
            scraper.proxies = {"http": proxy_url, "https": proxy_url}
        if budget is not None:
            scraper = BudgetedScraper(scraper, budget)
        if budget is not None and budget.max_requests <= 0:
            scraper = None
        if scraper is not None:
            scraper = portal_access.CircuitBreakerScraper(
                scraper, portal_breaker,
            )

    network_allowed = bool(
        scraper is not None
        and (budget is None or not budget.exhausted)
    )
    access_restricted = bool(portal_breaker.tripped)
    request_phases: dict[str, dict[str, int]] = {}
    targeted_result: dict[str, Any] | None = None
    if targeted_mode:
        # Standalone targeted execution: no Phase A global district discovery,
        # no Phase B full acquisition/reference scrape and no Phase C global
        # rent refresh.  Only the canonical plan targets are processed.
        # Migrate the existing schemas before the first write so legacy
        # reference tables receive the shared listing-row columns.
        create_state_schema(state_db)
        rp.create_rent_cache_schema(rent_db)
        targeted_result = targeted_collection.execute_targeted_plan(
            execute_targeted_plan, config, scraper,
            state_db=state_db, rent_db=rent_db, history_db=history_db,
            breaker=portal_breaker, plan_limit=targeted_plan_limit,
        )
        access_restricted = bool(
            access_restricted or targeted_result.get("access_restricted")
        )
        network_allowed = False
        sale_active = False
        log.info(
            "Targeted collection finished: outcome=%s requests=%s/%s",
            targeted_result.get("outcome"),
            (targeted_result.get("request_budget") or {}).get("requests_used"),
            (targeted_result.get("request_budget") or {}).get("max_requests"),
        )
    else:
        sale_active = bool(not skip_sale and not rescore_only and network_allowed)
    if sale_active and not pilot:
        log.info("Phase A: discovering live district codes...")
        _phase_before = (
            (budget.requests, budget.successes) if budget is not None else (0, 0)
        )
        try:
            discovered = dd.discover_all_districts(
                str(CITIES_FILE), scraper,
                delay=float(config.get("scraper", {}).get("request_delay_seconds", 2)),
                pages_to_scrape=20,
            )
        except portal_access.PortalAccessRestricted as exc:
            access_restricted = True
            network_allowed = False
            sale_active = False
            log.error(
                "ACCESS_RESTRICTED during district discovery: %s; stopping "
                "portal collection and preserving checkpoints", exc,
            )
            discovered = {}
        if budget is not None:
            request_phases["district_discovery"] = {
                "requests": budget.requests - _phase_before[0],
                "successes": budget.successes - _phase_before[1],
            }
        for key, info in discovered.items():
            if isinstance(info, dict):
                district_map[key] = info.get("code") or ""
                if info.get("code"):
                    city_codes[key] = info["code"]
    elif sale_active and pilot:
        log.info(
            "Pilot mode: skipping global district discovery to keep network "
            "requests inside the selected pilot areas and request budget."
        )
    if not skip_sale and not rescore_only and dry_run:
        create_state_schema(state_db)
        if not pilot:
            with_code = sum(1 for code in district_map.values() if code)
            print(f"\nDry run: {len(district_map)} state-qualified areas, "
                  f"{with_code} with district codes")
            for key in sorted(district_map):
                print(f"  {key} → code={district_map[key] or 'keyword'}")
        return

    _sale_phase_before = (
        (budget.requests, budget.successes) if budget is not None else (0, 0)
    )
    if sale_active:
        log.info("Phase B: scraping sale listings...")
        create_state_schema(state_db)
        cities = load_cities()
        candidates = [
            (state, area) for state, areas in cities.items() for area in areas
            if not target_area or target_area.lower() in area.lower()
        ]
        if pilot:
            pilot_areas = {
                str(item).strip() for item in (
                    config.get("pilot", {}).get("areas") or []
                ) if str(item).strip()
            }
            if pilot_areas:
                candidates = [
                    pair for pair in candidates
                    if pgb.area_key(pair[0], pair[1]) in pilot_areas
                    or pair[1].lower() in {item.lower() for item in pilot_areas}
                ]
        if max_areas:
            candidates = candidates[:max_areas]
        sale_generation = ""
        sale_generation_started = ""
        sale_scope = target_area or f"max_areas={max_areas or 'all'}"
        # The actual planned scope is captured before the resume filter;
        # ``candidates`` itself is not emptied during successful processing.
        sale_planned_scope = list(candidates)
        if resume:
            generation_info = latest_collection_generation(state_db, "acquisition")
            if generation_info and str(generation_info.get("scope") or "") == sale_scope:
                sale_generation = generation_info["generation_id"]
                sale_generation_started = generation_info["started_at"]
            else:
                sale_generation = new_collection_generation(
                    sale_scope, "acquisition",
                )
                sale_generation_started = register_collection_generation(
                    state_db, sale_generation, sale_scope, "acquisition",
                )
            filtered: list[tuple[str, str]] = []
            for state, area_name in candidates:
                code = district_map.get(pgb.area_key(state, area_name)) or None
                expected_url = build_sale_url(
                    code, area_name, 1, config, "acquisition",
                )
                state_info = get_scrape_state(state_db, state, area_name, "sale")
                compatible = bool(
                    state_info
                    and state_info["completed"]
                    and resume_state_compatible(
                        state_info, _search_param_hash(expected_url),
                        purpose="acquisition",
                    )
                    and str(state_info.get("collection_generation") or "")
                    == str(sale_generation)
                )
                if compatible:
                    continue
                filtered.append((state, area_name))
            candidates = filtered
        else:
            sale_generation = new_collection_generation(
                sale_scope, "acquisition",
            )
            sale_generation_started = register_collection_generation(
                state_db, sale_generation, sale_scope, "acquisition",
            )

        progress = tqdm(candidates, desc="Phase B", unit="area", leave=True,
                        bar_format="{desc}: {n_fmt}/{total_fmt} [{elapsed}<{remaining}]")
        for state, area_name in progress:
            if budget is not None and budget.exhausted:
                log.warning("Request budget exhausted before %s; stopping sale phase", area_name)
                break
            progress.set_postfix_str(area_name[:30], refresh=False)
            code = district_map.get(pgb.area_key(state, area_name)) or None
            try:
                count = scrape_sale_area(
                    state, area_name, code, config, scraper,
                    state_db, resume=resume,
                    collection_generation=sale_generation,
                    generation_started_at=sale_generation_started,
                    raw_sample_dir=(
                        str(output("raw_samples")) if pilot else None
                    ),
                )
            except portal_access.PortalAccessRestricted as exc:
                access_restricted = True
                network_allowed = False
                log.error(
                    "ACCESS_RESTRICTED during sale acquisition (%s [%s]): %s; "
                    "stopping all portal collection", area_name, state, exc,
                )
                break
            log.info("  %s [%s]: %s listings parsed", area_name, state, count)
        progress.close()
        if sale_generation:
            sale_outcome = collection_generation_outcome(
                state_db, sale_generation, "sale", sale_planned_scope,
                access_restricted=access_restricted,
                budget_exhausted=bool(budget is not None and budget.exhausted),
            )
            record_collection_generation_outcome(
                state_db, sale_generation, sale_outcome["outcome"], sale_outcome,
            )
            log.info(
                "Sale collection generation %s outcome: %s (%s)",
                sale_generation, sale_outcome["outcome"],
                json.dumps(sale_outcome["counts"], sort_keys=True),
            )
    elif not rescore_only and not skip_sale:
        log.info("Sale scrape skipped: no network client or request budget.")
    elif not rescore_only:
        log.info("Skipping sale scrape; using existing sale_listings data.")
        if not Path(state_db).exists() or not Path(rent_db).exists():
            log.warning("State/rent DB missing; run a full scrape first.")
    if budget is not None:
        request_phases["sale_acquisition"] = {
            "requests": budget.requests - _sale_phase_before[0],
            "successes": budget.successes - _sale_phase_before[1],
        }

    if scrape_reference and not rescore_only and network_allowed:
        log.info("Phase B2: scraping separate market-reference observations...")
        _reference_phase_before = (
            (budget.requests, budget.successes) if budget is not None else (0, 0)
        )
        create_state_schema(state_db)
        cities = load_cities()
        reference_candidates = [
            (state, area) for state, areas in cities.items() for area in areas
            if not target_area or target_area.lower() in area.lower()
        ]
        if pilot:
            pilot_areas = {
                str(item).strip() for item in (
                    config.get("pilot", {}).get("areas") or []
                ) if str(item).strip()
            }
            if pilot_areas:
                reference_candidates = [
                    pair for pair in reference_candidates
                    if pgb.area_key(pair[0], pair[1]) in pilot_areas
                    or pair[1].lower() in {item.lower() for item in pilot_areas}
                ]
        if max_areas:
            reference_candidates = reference_candidates[:max_areas]
        reference_generation = ""
        reference_generation_started = ""
        reference_planned_scope = list(reference_candidates)
        reference_scope = target_area or f"max_areas={max_areas or 'all'}"
        if resume:
            generation_info = latest_collection_generation(
                state_db, "market_reference",
            )
            # Resume only into a generation with the same intended scope.
            # A checkpoint from a narrower/different scope must not be
            # silently extended into full-market reference coverage.
            if (
                generation_info
                and str(generation_info.get("scope") or "") == reference_scope
            ):
                reference_generation = generation_info["generation_id"]
                reference_generation_started = generation_info["started_at"]
            else:
                reference_generation = new_collection_generation(
                    reference_scope, "market_reference",
                )
                reference_generation_started = register_collection_generation(
                    state_db, reference_generation, reference_scope,
                    "market_reference",
                )
        else:
            reference_generation = new_collection_generation(
                reference_scope, "market_reference",
            )
            reference_generation_started = register_collection_generation(
                state_db, reference_generation, reference_scope,
                "market_reference",
            )
        for state, area_name in tqdm(
            reference_candidates, desc="Reference", unit="area", leave=True,
        ):
            if budget is not None and budget.exhausted:
                log.warning("Request budget exhausted; stopping reference phase")
                break
            if access_restricted:
                break
            code = district_map.get(pgb.area_key(state, area_name)) or None
            try:
                scrape_sale_area(
                    state, area_name, code, config, scraper, state_db,
                    resume=resume, purpose="market_reference",
                    collection_generation=reference_generation,
                    generation_started_at=reference_generation_started,
                    raw_sample_dir=(
                        str(output("raw_samples")) if pilot else None
                    ),
                )
            except portal_access.PortalAccessRestricted as exc:
                access_restricted = True
                network_allowed = False
                log.error(
                    "ACCESS_RESTRICTED during reference collection (%s [%s]): %s; "
                    "stopping all portal collection", area_name, state, exc,
                )
                break
        if reference_generation:
            reference_outcome = collection_generation_outcome(
                state_db, reference_generation, "sale_reference",
                reference_planned_scope,
                access_restricted=access_restricted,
                budget_exhausted=bool(budget is not None and budget.exhausted),
            )
            record_collection_generation_outcome(
                state_db, reference_generation, reference_outcome["outcome"],
                reference_outcome,
            )
            log.info(
                "Reference collection generation %s outcome: %s (%s)",
                reference_generation, reference_outcome["outcome"],
                json.dumps(reference_outcome["counts"], sort_keys=True),
            )
        if budget is not None:
            request_phases["market_reference"] = {
                "requests": budget.requests - _reference_phase_before[0],
                "successes": budget.successes - _reference_phase_before[1],
            }

    create_state_schema(state_db)
    rp.create_rent_cache_schema(rent_db)

    _rent_phase_before = (
        (budget.requests, budget.successes) if budget is not None else (0, 0)
    )
    if not rescore_only and network_allowed:
        log.info("Phase C: refreshing rents for stale projects...")
        projects = collect_unique_projects(state_db)
        general_rent_cap = int(
            config.get("scraper", {}).get("max_rent_projects", 0) or 0
        )
        if general_rent_cap > 0 and len(projects) > general_rent_cap:
            projects.sort(
                key=lambda item: (
                    -int(item.get("sale_listing_count") or 0),
                    str(item.get("project_name") or ""),
                )
            )
            log.info(
                "Capping rent refresh to the top %s of %s sale projects "
                "(configured request-bounded run)",
                general_rent_cap, len(projects),
            )
            projects = projects[:general_rent_cap]
        if pilot:
            max_projects = int(
                config.get("pilot", {}).get("max_rent_projects", 20)
            )
            projects.sort(
                key=lambda item: (
                    -int(item.get("sale_listing_count") or 0),
                    str(item.get("project_name") or ""),
                )
            )
            restricted = len(projects) > max_projects
            projects = projects[:max_projects]
            log.info(
                "Pilot mode rent scope: %s projects from the isolated pilot sale "
                "DB%s", len(projects),
                f" (capped to {max_projects})" if restricted else "",
            )
        try:
            scrape_rent_for_projects(
                projects, config, scraper, refresh=refresh_rent,
                state_db=state_db, rent_db=rent_db,
            )
        except portal_access.PortalAccessRestricted as exc:
            access_restricted = True
            network_allowed = False
            log.error(
                "ACCESS_RESTRICTED during rent refresh: %s; stopping portal "
                "collection and keeping all checkpoints", exc,
            )
    if budget is not None:
        request_phases["rent_refresh"] = {
            "requests": budget.requests - _rent_phase_before[0],
            "successes": budget.successes - _rent_phase_before[1],
        }

    log.info("Phase D/E: scoring, ranking and writing outputs...")
    scored, unscored = calculate_all_metrics(state_db, config, rent_db=rent_db)
    if targeted_mode:
        execution_mode = "TARGETED_REFRESH"
    else:
        execution_mode = "RESCORE_ONLY" if rescore_only else (
            "PILOT" if pilot else (
                "RENT_ONLY" if skip_sale else (
                    "PARTIAL_REFRESH" if (target_area or max_areas) else "FULL_REFRESH"
                )
            )
        )
    run_started_at = utc_now_iso()
    _detail_phase_before = (
        (budget.requests, budget.successes) if budget is not None else (0, 0)
    )
    v3_result = v3_pipeline.process_v3(
        scored, unscored, config,
        state_db=state_db, rent_db=rent_db,
        history_db=history_db,
        # Targeted collection is complete before this deterministic pass; it
        # must not spend any more network requests or reach the paid-AI path.
        scraper=None if targeted_mode else scraper,
        verify_shortlist=False if targeted_mode else verify_shortlist,
        rescore_only=rescore_only,
        run_id=history_mod.new_run_id(),
        snapshot_date=history_mod.snapshot_date_today(),
        started_at=run_started_at,
        mode=execution_mode,
        collection_generation=(
            sale_generation if "sale_generation" in locals() and sale_generation
            else ""
        ),
        collection_scope=(
            f"targeted:{Path(str(execute_targeted_plan)).name}"
            if targeted_mode else (
                target_area or (f"max_areas={max_areas}" if max_areas else "all")
            )
        ),
    )
    if budget is not None:
        request_phases["detail_verification"] = {
            "requests": budget.requests - _detail_phase_before[0],
            "successes": budget.successes - _detail_phase_before[1],
        }
    if targeted_result is not None:
        targeted_collection.apply_queue_gaps(
            targeted_result, v3_result.get("research_queue_rows") or [],
        )
        v3_result["targeted_collection"] = targeted_result
        targeted_collection.write_targeted_collection_artifacts(
            output_path, targeted_result,
        )
    shortlist = v3_result["shortlist"]
    all_final_rows = v3_result["scored"] + v3_result["unscored"]
    recovery_artifacts = evidence_recovery.write_recovery_artifacts(
        PROJECT_ROOT, output_path, all_final_rows,
        state_db=state_db, rent_db=rent_db, history_db=history_db,
        config=config,
    )
    reference_artifacts = evidence_recovery.write_reference_source_artifacts(
        all_final_rows, output_path,
    )
    v3_result["evidence_recovery_summary"] = recovery_artifacts["summary"]
    v3_result["reference_source_summary"] = reference_artifacts["summary"]
    v3_result["reference_source_population_rows"] = reference_artifacts["rows"]
    scored.sort(key=lambda row: (
        float(row.get("_adjusted_score_raw") or 0.0),
        float(row.get("_revised_investment_score_raw") or 0.0),
        1 if row.get("default_shortlist_eligible") == "yes" else 0,
    ), reverse=True)
    unscored.sort(key=lambda row: (row.get("state") or "", row.get("area_name") or "",
                                  row.get("project_name") or ""))

    write_csv(scored, output("all_sales_listings.csv"), SCORED_FIELDS)
    write_csv(unscored, output("unscored_sales_listings.csv"), UNSCORED_FIELDS)
    write_csv(shortlist, output("top_shortlist.csv"), SCORED_FIELDS)
    write_csv(
        v3_result["project_rows"], output("best_project_ranking.csv"),
        project_ranking.PROJECT_COLUMNS,
    )
    write_csv(
        v3_result.get("segment_rows", []), output("project_segment_ranking.csv"),
        project_ranking.SEGMENT_COLUMNS,
    )
    write_csv(
        v3_result.get("qualified_project_rows", []),
        output("best_projects_qualified.csv"),
        project_ranking.PROJECT_COLUMNS,
    )
    write_csv(
        v3_result.get("segment_rows", []),
        output("project_eligibility_audit.csv"),
        project_ranking.SEGMENT_COLUMNS,
    )
    write_csv(
        v3_result.get("research_queue_rows", []),
        output("project_research_queue.csv"), research_queue.QUEUE_COLUMNS,
    )
    write_csv(
        v3_result.get("targeted_collection_plan_rows", []),
        output("targeted_collection_plan.csv"),
        research_queue.TARGETED_PLAN_COLUMNS,
    )
    write_csv(
        v3_result.get("opportunity_watchlist_rows", []),
        output("opportunity_watchlist.csv"), OPPORTUNITY_FIELDS,
    )
    write_csv(
        v3_result.get("market_reference_rows", []),
        output("market_reference_comparables.csv"),
        v3_pipeline.REFERENCE_AUDIT_FIELDS,
    )
    write_csv(
        v3_result.get("data_integrity_rows", []),
        output("data_integrity_audit.csv"),
        DATA_INTEGRITY_FIELDS,
    )
    write_csv(
        v3_result.get("rental_match_audit_rows", []),
        output("rental_match_audit.csv"),
        v3_pipeline.RENTAL_AUDIT_FIELDS,
    )
    write_csv(
        v3_result["suspicious_rows"], output("suspicious_listings.csv"),
        v3_pipeline.SUSPICIOUS_FIELDS,
    )
    write_csv(
        v3_result["project_history_rows"], output("project_history.csv"),
        ["Snapshot Month"] + project_ranking.PROJECT_COLUMNS,
    )
    audit_fields = list(v3_result["verification_audit_rows"][0].keys()) if v3_result["verification_audit_rows"] else [
        "listing_id", "project_name", "price", "verification_status",
        "verification_freshness_status", "evidence_level",
    ]
    write_csv(
        v3_result["verification_audit_rows"], output("verification_audit.csv"),
        audit_fields,
    )
    project_rank_rows = [
        {**row, "Rank": row.get("Rank") if isinstance(row.get("Rank"), int) else "—"}
        for row in v3_result["project_rows"]
    ]
    best_project_rows = [
        {
            **row,
            "Rank": row.get("Rank") if isinstance(row.get("Rank"), int) else "—",
        }
        for row in v3_result["project_rows"]
    ]
    # Excel audit previews are capped for practical workbook size; the
    # complete provenance/audit rows remain in the CSV files.
    workbook_audit_limit = 2000
    data_quality_preview = _workbook_audit_preview(
        v3_result.get("data_integrity_rows", []), workbook_audit_limit,
    )
    verification_preview = _workbook_audit_preview(
        v3_result.get("verification_audit_rows", []), workbook_audit_limit,
    )
    segment_reason_counts = Counter(
        reason.strip()
        for row in v3_result.get("segment_rows", [])
        for reason in str(row.get("Qualification Reasons") or "").split(";")
        if reason.strip()
    )
    eligibility_reason_counts = Counter(
        str(reason).strip()
        for row in all_final_rows
        for reason in (
            row.get("_eligibility_reason_list")
            or str(row.get("eligibility_reasons") or "").split(";")
        )
        if str(reason).strip()
    )
    top_project_reasons = "; ".join(
        f"{reason} ({count})"
        for reason, count in segment_reason_counts.most_common(6)
    ) or "no qualification reasons recorded"
    top_property_reasons = "; ".join(
        f"{reason} ({count})"
        for reason, count in eligibility_reason_counts.most_common(6)
    ) or "no qualification reasons recorded"
    qualified_projects = v3_result.get("qualified_project_rows", [])
    qualified_property_rows = shortlist
    qualified_project_sheet_rows = [
        {
            **row,
            "Rank": row.get("Rank")
            if isinstance(row.get("Rank"), int) else "—",
        }
        for row in qualified_projects
    ]
    qualified_property_sheet_rows = list(qualified_property_rows)
    project_qualification_note = (
        f"QUALIFIED PROJECTS: {len(qualified_projects)}. "
        "Only a project whose strongest segment passes every current evidence gate "
        "is ranked here; zero rows means no investment recommendation is being "
        "made. "
        f"{len(v3_result.get('segment_rows', []))} unranked project/segment "
        "evidence rows are retained in 'Project Eligibility Audit' for diagnosis. "
        f"Top qualification blockers: {top_project_reasons}."
    )
    property_qualification_note = (
        f"QUALIFIED PROPERTIES: {len(qualified_property_rows)}. "
        "Only individual rows with investment_data_eligible=yes under all current "
        "evidence gates are listed here; zero means no investment recommendation. "
        f"Top eligibility blockers: {top_property_reasons}."
    )
    recovery_summary = recovery_artifacts["summary"]
    evidence_recovery_note = (
        "Evidence recovery audit: "
        f"{recovery_summary.get('rent_observations_total', 0)} rent observations "
        f"({recovery_summary.get('rent_observations_recoverable', 0)} recoverable); "
        f"{recovery_summary.get('cached_detail_payloads_total', 0)} cached detail "
        f"payloads ({recovery_summary.get('cached_detail_payloads_recovered', 0)} "
        "reparsed to matched detail evidence); "
        f"{recovery_summary.get('legacy_sale_observations_missing_provenance', 0)} "
        "legacy sale observations still missing provenance. The full report is "
        "evidence_recovery_report.csv; nothing was inferred from price magnitude."
    )
    research_queue_note = (
        "RESEARCH PRIORITY ONLY — NOT AN INVESTMENT RANKING. "
        f"{len(v3_result.get('research_queue_rows', []))} canonical, non-marketing "
        "segment rows ranked on evidence-readiness, usable sale-unit coverage, "
        "existing compatible evidence, freshness/identity quality and acquisition-"
        "budget suitability. No yield, net-worth, discount or provisional score is "
        "used. The top "
        f"{len(v3_result.get('targeted_collection_plan_rows', []))} rows are the "
        "bounded targeted collection plan (targeted_collection_plan.csv)."
    )
    recovery_workbook_rows = sorted(
        recovery_artifacts["recovery_rows"],
        key=lambda row: (
            0 if str(row.get("recovery_decision") or "").startswith("RECOVERED") else 1,
            str(row.get("evidence_family") or ""),
            str(row.get("listing_id") or ""),
        ),
    )[:workbook_audit_limit]
    queue_preview = v3_result.get("research_queue_rows", [])[:workbook_audit_limit]
    eligibility_preview = v3_result.get("segment_rows", [])
    reference_preview = v3_result.get("reference_source_population_rows", [])
    if not reference_preview:
        # Rebuild the audit rows only for the workbook preview if the pipeline
        # caller did not retain the exported list.
        reference_preview = evidence_recovery.build_reference_source_audit(
            all_final_rows
        )[:workbook_audit_limit]
    wrote_workbook = excel_export.export_workbook(
        output("rental_yield_v3.xlsx"),
        [
            ("Best Projects — Qualified", qualified_project_sheet_rows,
             project_ranking.PROJECT_COLUMNS),
            ("Qualified Properties", qualified_property_sheet_rows,
             SCORED_FIELDS),
            ("Project Research Queue", queue_preview,
             research_queue.QUEUE_COLUMNS),
            ("Project Eligibility Audit", eligibility_preview,
             project_ranking.SEGMENT_COLUMNS),
            ("Opportunity Watchlist",
             v3_result.get("opportunity_watchlist_rows", []), OPPORTUNITY_FIELDS),
            ("Evidence Recovery", recovery_workbook_rows,
             evidence_recovery.RECOVERY_COLUMNS),
            ("Data Quality", data_quality_preview,
             DATA_INTEGRITY_FIELDS),
            ("Project History", v3_result["project_history_rows"],
             ["Snapshot Month"] + project_ranking.PROJECT_COLUMNS),
            ("Suspicious Listings", v3_result["suspicious_rows"],
             v3_pipeline.SUSPICIOUS_FIELDS),
            ("Verification Audit", verification_preview, audit_fields),
            ("Reference Source Audit", reference_preview[:workbook_audit_limit],
             evidence_recovery.REFERENCE_SOURCE_AUDIT_COLUMNS),
        ],
        notes=[
            "Release status: FULL_REFRESH_PARTIAL. Asking prices and rents are "
            "advertised observations, not achieved transactions or signed tenancies.",
            "A live listing page is not proof that the unit is genuinely available "
            "at that price. No paid-AI call was made during this offline rescue.",
            "Best Projects — Qualified and Qualified Properties contain ONLY rows "
            "that pass every existing quality gate. Zero qualified rows means no "
            "investment recommendation is being made.",
            "Project Research Queue is an evidence-collection priority list, NOT "
            "an investment ranking. It uses no yield, net-worth or discount reward.",
            "Required monthly rent fields are hypothetical break-even scenarios "
            "using the configured model; they are NOT estimated achievable rents.",
            "Observed prices are advertised asking prices, not market valuations. "
            "Review Evidence Recovery, Project Eligibility Audit, suspicious_listings.csv "
            "and verification_audit.csv before contacting agents.",
            "Project ranking confidence uses qualifying independent monthly "
            "observations (3 minimum, 6+ stronger). Unknown history is not confirmed.",
            f"Workbook audit sheets are capped at {workbook_audit_limit} rows where "
            "marked; complete data remains in the CSV files.",
        ],
        sheet_notes={
            "Best Projects — Qualified": project_qualification_note,
            "Qualified Properties": property_qualification_note,
            "Project Research Queue": research_queue_note,
            "Evidence Recovery": evidence_recovery_note,
        },
    )
    if wrote_workbook:
        log.info("Wrote Excel workbook to %s", output("rental_yield_v3.xlsx"))
    else:
        log.warning("openpyxl unavailable; skipped workbook export (CSV outputs are complete).")
    write_rent_listings_csv(rent_db, output("all_rentals_listings.csv"))

    # On rescore-only runs, recover codes already stored on sale listings.
    if not city_codes:
        conn = sqlite3.connect(state_db)
        try:
            for state, area, code in conn.execute(
                "SELECT state, area_name, MAX(district_code) FROM sale_listings "
                "WHERE district_code IS NOT NULL AND district_code != '' "
                "GROUP BY state, area_name"
            ):
                city_codes[pgb.area_key(state, area)] = code
        finally:
            conn.close()

    write_area_progress_csv(
        state_db, rent_db, str(CITIES_FILE), city_codes,
        output_path=output("area_progress.csv"),
    )
    portal_snapshot = portal_breaker.snapshot()
    portal_snapshot["network_client_created"] = scraper is not None
    if rescore_only and scraper is None:
        portal_snapshot["status"] = "OFFLINE_RESCORE_NO_NETWORK_REQUESTS"
    detail_access_restricted = bool(
        (v3_result.get("detail_request_stats") or {}).get("access_restricted")
    )
    # Collection completion is the release gate.  It requires actual terminal
    # acquisition, rental and dedicated-reference coverage of the intended
    # market scope -- never a profitable/ranked project.  Evidence adequacy
    # and investment attractiveness are independent fields in run_metadata.
    release_status = collection_release_status(
        execution_mode=execution_mode,
        rescore_only=rescore_only,
        targeted_mode=targeted_mode,
        access_restricted=access_restricted,
        detail_access_restricted=detail_access_restricted,
        collection_completion=v3_result.get("collection_completion"),
    )
    write_run_metadata(
        config, scored, unscored, shortlist, v3_result,
        state_db=state_db, rent_db=rent_db, history_db=history_db,
        output_path=output("run_metadata.json"), request_budget=budget,
        phase_requests=request_phases,
        release_status=release_status, portal_access=portal_snapshot,
    )
    print_summary(scored, shortlist, unscored)
    log.info("Scraper run complete.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="PropertyGuru Rental Yield Scraper & Scoring System"
    )
    parser.add_argument("--resume", action="store_true",
                        help="Resume/skip completed sale areas (default: refresh all)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Discover district codes and preview only")
    parser.add_argument("--max-areas", type=int, default=None,
                        help="Limit number of areas to scrape (testing)")
    parser.add_argument("--proxy", type=str, default=None,
                        help="HTTP/HTTPS proxy URL")
    parser.add_argument("--area", type=str, default=None,
                        help="Scrape only areas whose name contains this text")
    parser.add_argument("--skip-sale", action="store_true",
                        help="Skip Phase A/B and refresh/score rents from existing sales")
    parser.add_argument("--refresh-rent", action="store_true",
                        help="Ignore the rent cache TTL and re-search every project")
    parser.add_argument("--rescore-only", action="store_true",
                        help="No network: recalculate all metrics and outputs from existing DB")
    parser.add_argument("--verify-shortlist", action="store_true",
                        help="Fetch budgeted candidate detail pages even during "
                             "--rescore-only, then run selective DeepSeek review "
                             "when a key is configured")
    parser.add_argument("--scrape-reference", action="store_true",
                        help="Also collect separate market-reference asking prices "
                             "without the acquisition budget filter")
    parser.add_argument("--pilot", action="store_true",
                        help="Isolated pilot mode: separate databases/output, "
                             "explicit request budget, no paid AI calls")
    parser.add_argument("--request-budget", type=int, default=None,
                        help="Strict maximum network requests for this run")
    parser.add_argument("--state-db", type=str, default=None,
                        help="Override scrape-state SQLite path")
    parser.add_argument("--rent-db", type=str, default=None,
                        help="Override rent-cache SQLite path")
    parser.add_argument("--history-db", type=str, default=None,
                        help="Override market-history SQLite path")
    parser.add_argument("--output-dir", type=str, default=None,
                        help="Override output directory")
    parser.add_argument("--max-sale-pages-per-area", type=int, default=None,
                        help="Bound acquisition depth per area (0 = full)")
    parser.add_argument("--reference-max-pages", type=int, default=None,
                        help="Bound reference pages per area")
    parser.add_argument("--max-rent-projects", type=int, default=None,
                        help="Bound the number of projects refreshed for rent")
    parser.add_argument("--execute-targeted-plan", type=str, default=None,
                        metavar="PATH",
                        help="Execute only the canonical targeted collection "
                             "plan CSV (no global discovery/full acquisition); "
                             "requires --request-budget")
    parser.add_argument("--targeted-plan-limit", type=int, default=None,
                        help="Execute only the first N ranked rows of the "
                             "targeted plan (used for the initial 5-segment batch)")
    parser.add_argument("--disable-ai", action="store_true",
                        help="Explicitly disable all paid AI classification and "
                             "price-correction calls for this run")
    parser.add_argument("--browser-fetch", action="store_true",
                        help="Fetch portal pages through a normal visible Chrome "
                             "window (for pages rejected by the HTTP client); "
                             "no stealth/CAPTCHA/proxy bypass is used")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="Verbose debug logging")
    args = parser.parse_args()

    if args.rescore_only and (args.refresh_rent or args.scrape_reference):
        parser.error(
            "--rescore-only is offline and cannot be combined with "
            "--refresh-rent or --scrape-reference"
        )
    if args.rescore_only and args.pilot:
        parser.error("--rescore-only cannot be combined with --pilot")
    if args.dry_run and (
        args.refresh_rent or args.scrape_reference or args.verify_shortlist
    ):
        parser.error("--dry-run cannot be combined with collection flags")
    if args.max_areas is not None and args.max_areas <= 0:
        parser.error("--max-areas must be positive")
    for name, value in (
        ("--max-sale-pages-per-area", args.max_sale_pages_per_area),
        ("--reference-max-pages", args.reference_max_pages),
        ("--max-rent-projects", args.max_rent_projects),
    ):
        if value is not None and value <= 0:
            parser.error(f"{name} must be positive")
    if args.pilot and args.request_budget is not None and args.request_budget <= 0:
        parser.error("pilot --request-budget must be positive")
    if args.targeted_plan_limit is not None and args.targeted_plan_limit <= 0:
        parser.error("--targeted-plan-limit must be positive")
    if args.execute_targeted_plan:
        conflict_names = [
            name for name, active in (
                ("--rescore-only", args.rescore_only),
                ("--dry-run", args.dry_run),
                ("--pilot", args.pilot),
                ("--skip-sale", args.skip_sale),
                ("--refresh-rent", args.refresh_rent),
                ("--scrape-reference", args.scrape_reference),
                ("--verify-shortlist", args.verify_shortlist),
                ("--area", args.area),
                ("--max-areas", args.max_areas),
                ("--max-sale-pages-per-area", args.max_sale_pages_per_area),
                ("--reference-max-pages", args.reference_max_pages),
                ("--max-rent-projects", args.max_rent_projects),
            ) if active
        ]
        if conflict_names:
            parser.error(
                "--execute-targeted-plan cannot be combined with "
                + ", ".join(conflict_names)
            )
        if args.request_budget is None or args.request_budget <= 0:
            parser.error("--execute-targeted-plan requires positive --request-budget")

    env_utils.load_dotenv(PROJECT_ROOT / ".env")
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    try:
        run_scraper(
            resume=args.resume,
            dry_run=args.dry_run,
            max_areas=args.max_areas,
            proxy_url=args.proxy,
            target_area=args.area,
            skip_sale=args.skip_sale,
            rescore_only=args.rescore_only,
            refresh_rent=args.refresh_rent,
            verify_shortlist=args.verify_shortlist,
            scrape_reference=args.scrape_reference,
            pilot=args.pilot,
            state_db=args.state_db,
            rent_db=args.rent_db,
            history_db=args.history_db,
            output_dir=args.output_dir,
            request_budget=args.request_budget,
            max_sale_pages_per_area=args.max_sale_pages_per_area,
            reference_max_pages=args.reference_max_pages,
            max_rent_projects=args.max_rent_projects,
            execute_targeted_plan=args.execute_targeted_plan,
            targeted_plan_limit=args.targeted_plan_limit,
            disable_ai=args.disable_ai,
            browser_fetch=args.browser_fetch,
        )
    except KeyboardInterrupt:
        log.info("Interrupted by user")
        sys.exit(1)
    except Exception as exc:
        log.exception("Fatal error: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
