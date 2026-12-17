#!/usr/bin/env python3
"""Rent scraping, canonical rental storage and compatible-unit estimation (v3.1).

Key corrections over v3.0
-------------------------
* Rental observations are stored separately from their project association.
  A source listing can never be silently reassigned from Project A to Project
  B by ``INSERT OR REPLACE``.  A listing that matches two incompatible
  projects is marked ``AMBIGUOUS`` and excluded from qualified statistics.
* The cache is keyed by ``canonical_project_id``; project names are display
  aliases only.
* A subject-aware estimator requires compatible project identity, whole-unit
  long-term rental, bedroom count, property/layout type, floor area within
  the configured band, fresh observations and independent rental units.
* Project-wide rent PSF/median fallback is never a qualified estimate.  An
  expanded-area or cross-bedroom estimate is retained only as clearly
  separated indicative information.
* Confidence is count-based (HIGH >= 5, MEDIUM 3-4, LOW 2, INDICATIVE 1,
  NONE 0 independent compatible units).  These are screening thresholds, not
  probabilities.
* The asking-to-achieved haircut is applied exactly once and the raw asking
  median is exported alongside it.

Legacy v1 caches are backed up and reset (they contained cross-project,
sale-price contamination).  Legacy v2 observations are migrated with their
raw fields preserved; because their whole-unit/frequency semantics were not
recorded they remain auditable but do not automatically qualify.
"""

from __future__ import annotations

import json
import logging
import math
import re
import shutil
import sqlite3
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

import cloudscraper

import identity
import pg_common as pgb
import segments
from portal_access import PortalAccessRestricted

log = logging.getLogger(__name__)

SCHEMA_VERSION = 5
MIN_MONTHLY_RENT = 300.0
MAX_MONTHLY_RENT = 50_000.0
MIN_AREA_SQFT = 100.0
MAX_AREA_SQFT = 10_000.0
MIN_RENT_PSF = 0.20
MAX_RENT_PSF = 50.0

CONFIDENCE_ORDER = {
    "none": 0, "indicative": 1, "low": 2, "medium": 3, "high": 4,
}

# v3.1.2 diagnostic reasons.  These replace the ambiguous ``not_whole_unit``
# label which conflated confirmed room lets with missing legacy provenance.
LEGACY_RENT_PROVENANCE_MISSING = "LEGACY_RENT_PROVENANCE_MISSING"
WHOLE_UNIT_STATUS_UNKNOWN = "WHOLE_UNIT_STATUS_UNKNOWN"
CONFIRMED_ROOM_OR_PARTIAL_RENT = "CONFIRMED_ROOM_OR_PARTIAL_RENT"
RENTAL_TERM_UNKNOWN = "RENTAL_TERM_UNKNOWN"
RENTAL_TERM_SHORT_TERM = "RENTAL_TERM_SHORT_TERM"
RENT_FREQUENCY_UNKNOWN = "RENT_FREQUENCY_UNKNOWN"
RENT_FREQUENCY_NOT_MONTHLY = "RENT_FREQUENCY_NOT_MONTHLY"
AREA_UNIT_UNKNOWN = "AREA_UNIT_UNKNOWN"
NO_PROJECT_RENT_OBSERVATIONS = "NO_PROJECT_RENT_OBSERVATIONS"
NO_COMPATIBLE_SEGMENT_RENTS = "NO_COMPATIBLE_SEGMENT_RENTS"
RENT_EVIDENCE_EXPIRED = "RENT_EVIDENCE_EXPIRED"

_VALID_RENT_AREA_UNITS = {"sqft", "sqm_converted", "converted_sqm"}
_LEGACY_RENT_STATUSES = {
    "legacy_v2_unverified", "legacy_v1_unverified", "legacy_unverified",
}


def _stored_rental_term(item: Mapping[str, Any]) -> str:
    """Persist advertisement-level monthly semantics without inventing a term.

    ``standard_monthly_unconfirmed`` means a standard monthly advertisement
    was observed; it is not a signed tenancy and no agreed duration is
    asserted.  Older current-parser tests/payloads that omitted the field get
    the same explicitly-unconfirmed label, while migrated legacy rows keep
    ``unknown``.
    """
    term = str(item.get("rental_term_status") or "").strip().lower()
    if term:
        return term
    if str(item.get("evidence_status") or "").lower() in _LEGACY_RENT_STATUSES:
        return "unknown"
    if str(item.get("rental_frequency") or "").lower() == "monthly":
        return "standard_monthly_unconfirmed"
    return "unknown"


def _observation_exclusion_reasons(
    obs: Mapping[str, Any], spec: Mapping[str, Any], *,
    area_tol: float, max_rent_age: float, current: datetime,
    require_whole: bool, require_monthly: bool,
) -> list[str]:
    """Return every applicable exclusion reason for one rent observation.

    Unlike the previous first-failure loop, all applicable evidence gaps are
    retained.  A legacy observation therefore reports provenance missing,
    unknown whole-unit status, unknown term and unknown frequency together,
    rather than mislabelling it as a confirmed room rental.
    """
    reasons: list[str] = []
    evidence_status = str(obs.get("evidence_status") or "").strip().lower()
    source_evidence = str(obs.get("source_evidence") or "").lower()
    if (
        evidence_status in _LEGACY_RENT_STATUSES
        or "legacy" in source_evidence
        or (not evidence_status and not obs.get("parser_version"))
    ):
        reasons.append(LEGACY_RENT_PROVENANCE_MISSING)
    if str(obs.get("identity_ambiguous") or "0") in {"1", "True", "true"}:
        reasons.append("project_identity_ambiguous")
    whole = str(obs.get("whole_unit_status") or "unknown").strip().lower()
    if require_whole:
        if whole in {"room", "room_or_partial", "partial"}:
            reasons.append(CONFIRMED_ROOM_OR_PARTIAL_RENT)
        elif whole != "whole":
            reasons.append(WHOLE_UNIT_STATUS_UNKNOWN)
    term = str(obs.get("rental_term_status") or "unknown").strip().lower()
    if term in {"", "unknown", "unconfirmed"}:
        reasons.append(RENTAL_TERM_UNKNOWN)
    elif term in {"short_term", "short-term", "short term", "nightly"}:
        reasons.append(RENTAL_TERM_SHORT_TERM)
    if require_monthly:
        frequency = str(obs.get("rental_frequency") or "unknown").strip().lower()
        if frequency in {"", "unknown", "none"}:
            reasons.append(RENT_FREQUENCY_UNKNOWN)
        elif frequency != "monthly":
            reasons.append(RENT_FREQUENCY_NOT_MONTHLY)
    area_unit = str(obs.get("area_unit_status") or "").strip().lower()
    if area_unit not in _VALID_RENT_AREA_UNITS:
        reasons.append(AREA_UNIT_UNKNOWN)
    if spec.get("bedrooms") is None:
        reasons.append("subject_bedrooms_unknown")
    else:
        obs_beds = _to_float(obs.get("bedrooms"))
        if obs_beds is None or int(obs_beds) != int(spec["bedrooms"]):
            reasons.append("bedroom_mismatch")
    if spec.get("property_class") != "unknown":
        obs_class = segments.property_class({
            "property_type": obs.get("property_type") or "",
        })
        if obs_class not in {"unknown", spec["property_class"]}:
            reasons.append("property_type_mismatch")
    subject_layout = spec.get("layout_type")
    obs_layout = str(obs.get("layout_type") or "standard")
    if (
        subject_layout in {"duplex", "dual_key", "penthouse"}
        or spec.get("bedrooms") is not None and spec["bedrooms"] >= 4
    ):
        if obs_layout != subject_layout:
            reasons.append("layout_mismatch")
    elif subject_layout == "standard" and obs_layout in {
        "duplex", "dual_key", "penthouse",
    }:
        reasons.append("layout_mismatch")
    subject_area = spec.get("area_sqft")
    obs_area = _to_float(obs.get("area_sqft"))
    if not subject_area or not obs_area:
        reasons.append("area_unresolved")
    elif abs(obs_area - subject_area) > subject_area * area_tol + 1e-9:
        reasons.append("area_outside_band")
    age = _age_days(obs.get("observed_at"), current)
    if age is None or age > max_rent_age:
        reasons.append(RENT_EVIDENCE_EXPIRED)
    return list(dict.fromkeys(reasons))


_ROOM_TERMS = re.compile(
    r"(?i)\b(?:room\s+(?:for\s+rent|rental|only)|master\s+room\s+for\s+rent|"
    r"single\s+room|middle\s+room|small\s+room|bilik\s+sewa|sewa\s+bilik|"
    r"partial\s+ownership|half\s+share|shared\s+room)\b|房间出租|单间出租|分租|合租"
)
_SHORT_TERM_TERMS = re.compile(
    r"(?i)\b(?:short[\s-]*term|daily|weekly|nightly|per\s+night|homestay|"
    r"airbnb|transient|hourly)\b|日租|短租|周租"
)
_FURNISHING_TERMS = (
    ("fully_furnished", re.compile(r"(?i)\b(?:fully|full)\s+furnished\b|全装修|家具齐全")),
    ("partially_furnished", re.compile(r"(?i)\bpart(?:ially|ial)[\s-]*furnished\b|半装修")),
    ("unfurnished", re.compile(r"(?i)\bunfurnished\b|无家具")),
)


class RentScrapeError(RuntimeError):
    """Raised when a rent search cannot be completed."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _age_days(value: str | None, now: datetime | None = None) -> float | None:
    parsed = _parse_iso(value)
    if not parsed:
        return None
    current = now or datetime.now(timezone.utc)
    return max((current - parsed).total_seconds() / 86400.0, 0.0)


# ---------------------------------------------------------------------------
# Schema and migration
# ---------------------------------------------------------------------------

def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}


def _backup_db(db_path: str, label: str) -> str:
    src = Path(db_path)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = src.with_name(f"{src.stem}.{label}-backup-{stamp}{src.suffix}")
    shutil.copy2(src, backup)
    return str(backup)


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS rent_observations (
            listing_id INTEGER PRIMARY KEY,
            project_title TEXT,
            rent REAL NOT NULL,
            bedrooms INTEGER,
            bedrooms_raw TEXT,
            bathrooms INTEGER,
            area_sqft REAL,
            area_source_value REAL,
            area_source_unit TEXT,
            area_unit_status TEXT,
            property_type TEXT,
            layout_type TEXT,
            whole_unit_status TEXT NOT NULL DEFAULT 'unknown',
            rental_frequency TEXT NOT NULL DEFAULT 'unknown',
            rental_term_status TEXT NOT NULL DEFAULT 'unknown',
            furnishing_status TEXT,
            agent_identifier TEXT,
            address TEXT,
            district TEXT,
            region TEXT,
            url TEXT,
            source_query TEXT,
            observed_at TEXT NOT NULL,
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
            canonical_rent_unit_id TEXT,
            photo_hash TEXT,
            identity_ambiguous INTEGER NOT NULL DEFAULT 0,
            evidence_status TEXT,
            source_evidence TEXT
        );

        CREATE TABLE IF NOT EXISTS rent_listing_projects (
            listing_id INTEGER NOT NULL,
            canonical_project_id TEXT NOT NULL,
            project_name TEXT NOT NULL,
            match_status TEXT NOT NULL DEFAULT 'MATCHED',
            source_query TEXT,
            first_seen TEXT,
            last_seen TEXT,
            PRIMARY KEY (listing_id, canonical_project_id)
        );

        CREATE TABLE IF NOT EXISTS rent_project_listings (
            canonical_project_id TEXT NOT NULL,
            project_name TEXT NOT NULL,
            listing_id INTEGER NOT NULL,
            project_title TEXT,
            rent REAL NOT NULL,
            bedrooms INTEGER,
            bathrooms INTEGER,
            area_sqft REAL,
            address TEXT,
            district TEXT,
            region TEXT,
            url TEXT,
            source_query TEXT,
            scraped_at TEXT NOT NULL,
            whole_unit_status TEXT,
            rental_frequency TEXT,
            rental_term_status TEXT,
            canonical_rent_unit_id TEXT,
            property_type TEXT,
            layout_type TEXT,
            PRIMARY KEY (canonical_project_id, listing_id)
        );

        CREATE INDEX IF NOT EXISTS idx_rent_listing_project
            ON rent_project_listings (canonical_project_id);

        CREATE TABLE IF NOT EXISTS rent_cache (
            canonical_project_id TEXT NOT NULL,
            project_name TEXT,
            bedrooms INTEGER NOT NULL,
            median_rent REAL NOT NULL,
            listing_count INTEGER NOT NULL,
            median_rent_psf REAL,
            scraped_at TEXT,
            PRIMARY KEY (canonical_project_id, bedrooms)
        );

        CREATE TABLE IF NOT EXISTS rent_project_stats (
            canonical_project_id TEXT PRIMARY KEY,
            project_name TEXT,
            listing_count INTEGER NOT NULL,
            median_rent REAL,
            median_rent_psf REAL,
            scraped_at TEXT
        );

        CREATE TABLE IF NOT EXISTS rent_project_searches (
            canonical_project_id TEXT PRIMARY KEY,
            project_name TEXT,
            searched_at TEXT NOT NULL,
            status TEXT NOT NULL,
            page_count INTEGER NOT NULL DEFAULT 0,
            result_count INTEGER NOT NULL DEFAULT 0,
            matched_count INTEGER NOT NULL DEFAULT 0,
            message TEXT
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rent_obs_project "
                 "ON rent_listing_projects (canonical_project_id)")


def _drop_rent_tables(conn: sqlite3.Connection) -> None:
    for table in (
        "rent_observations", "rent_listing_projects", "rent_project_listings",
        "rent_cache", "rent_project_stats", "rent_project_searches",
    ):
        conn.execute(f"DROP TABLE IF EXISTS {table}")


def _migrate_v2_rows(conn: sqlite3.Connection, tables: set[str]) -> None:
    """Preserve v2 raw observations and associations without inventing fields."""
    old_listings: list[sqlite3.Row] = []
    if "rent_project_listings" in tables:
        conn.row_factory = sqlite3.Row
        old_listings = conn.execute("SELECT * FROM rent_project_listings").fetchall()
    old_searches: list[sqlite3.Row] = []
    if "rent_project_searches" in tables:
        conn.row_factory = sqlite3.Row
        old_searches = conn.execute("SELECT * FROM rent_project_searches").fetchall()
    old_stats: list[sqlite3.Row] = []
    if "rent_project_stats" in tables:
        old_stats = conn.execute("SELECT * FROM rent_project_stats").fetchall()

    _drop_rent_tables(conn)
    _create_schema(conn)
    now = utc_now()
    name_to_project: dict[str, str] = {}
    for row in old_listings:
        data = dict(row)
        project_name = str(data.get("project_name") or "")
        region = str(data.get("region") or "")
        canonical = identity.canonical_project_id(project_name, region)
        name_to_project.setdefault(project_name, canonical)
        listing_id = data.get("listing_id")
        observed = str(data.get("scraped_at") or now)
        conn.execute(
            """INSERT OR REPLACE INTO rent_observations
               (listing_id, project_title, rent, bedrooms, bathrooms, area_sqft,
                property_type, layout_type, whole_unit_status, rental_frequency,
                furnishing_status, agent_identifier, address, district, region,
                url, source_query, observed_at, price_semantic_status,
                canonical_rent_unit_id, evidence_status, source_evidence,
                identity_ambiguous)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unknown', 'unknown', NULL, '',
                       ?, ?, ?, ?, ?, ?, 'UNRESOLVED', ?, 'legacy_v2_unverified',
                       'legacy_v2_migration', 0)""",
            (
                listing_id, data.get("project_title") or project_name,
                data.get("rent"), data.get("bedrooms"), data.get("bathrooms"),
                data.get("area_sqft"), "", "", data.get("address") or "",
                data.get("district") or "", region, data.get("url") or "",
                data.get("source_query") or project_name, observed,
                f"legacy-{listing_id}",
            ),
        )
        conn.execute(
            """INSERT OR REPLACE INTO rent_project_listings
               (canonical_project_id, project_name, listing_id, project_title,
                rent, bedrooms, bathrooms, area_sqft, address, district, region,
                url, source_query, scraped_at, whole_unit_status,
                rental_frequency, canonical_rent_unit_id, property_type, layout_type)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unknown',
                       'unknown', ?, '', '')""",
            (
                canonical, project_name, listing_id,
                data.get("project_title") or project_name, data.get("rent"),
                data.get("bedrooms"), data.get("bathrooms"), data.get("area_sqft"),
                data.get("address") or "", data.get("district") or "", region,
                data.get("url") or "", data.get("source_query") or project_name,
                observed, f"legacy-{listing_id}",
            ),
        )
        conn.execute(
            """INSERT OR REPLACE INTO rent_listing_projects
               (listing_id, canonical_project_id, project_name, match_status,
                source_query, first_seen, last_seen)
               VALUES (?, ?, ?, 'MATCHED', ?, ?, ?)""",
            (listing_id, canonical, project_name,
             data.get("source_query") or project_name, observed, observed),
        )
    for row in old_stats:
        data = dict(row)
        project_name = str(data.get("project_name") or "")
        canonical = name_to_project.get(project_name) or identity.canonical_project_id(
            project_name, "",
        )
        conn.execute(
            """INSERT OR REPLACE INTO rent_project_stats
               (canonical_project_id, project_name, listing_count, median_rent,
                median_rent_psf, scraped_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                canonical, project_name, data.get("listing_count") or 0,
                data.get("median_rent"), data.get("median_rent_psf"),
                data.get("scraped_at"),
            ),
        )
    for row in old_searches:
        data = dict(row)
        project_name = str(data.get("project_name") or "")
        canonical = name_to_project.get(project_name) or identity.canonical_project_id(
            project_name, "",
        )
        conn.execute(
            """INSERT OR REPLACE INTO rent_project_searches
               (canonical_project_id, project_name, searched_at, status,
                page_count, result_count, matched_count, message)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                canonical, project_name, data.get("searched_at") or now,
                data.get("status") or "ok", data.get("page_count") or 0,
                data.get("result_count") or 0, data.get("matched_count") or 0,
                data.get("message") or "",
            ),
        )


def create_rent_cache_schema(db_path: str) -> None:
    """Create/migrate the rent tables.  Migrations are idempotent."""
    conn = sqlite3.connect(db_path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = _existing_tables(conn)
        if version < 2 and tables:
            backup = _backup_db(db_path, "v1")
            log.warning(
                "Old rent cache schema (v%s) backed up to %s and reset; "
                "v1 data contained unvalidated cross-project rents.",
                version, backup,
            )
            _drop_rent_tables(conn)
            _create_schema(conn)
        elif version == 2 and tables:
            backup = _backup_db(db_path, "v2")
            log.warning(
                "Migrating rent cache schema v2 to v%s (backup: %s); legacy "
                "observations are retained for audit but not auto-qualified.",
                SCHEMA_VERSION, backup,
            )
            _migrate_v2_rows(conn, tables)
        elif version == 3 and tables:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(rent_observations)")
            }
            if "source_evidence" not in columns:
                backup = _backup_db(db_path, "v3")
                log.warning(
                    "Migrating rent cache schema v3 to v%s (backup: %s); "
                    "adding retained source_evidence.",
                    SCHEMA_VERSION, backup,
                )
                conn.execute(
                    "ALTER TABLE rent_observations ADD COLUMN source_evidence TEXT"
                )
                conn.execute(
                    "UPDATE rent_observations SET source_evidence = "
                    "'legacy_v3_migration' WHERE source_evidence IS NULL"
                )
            _create_schema(conn)
        elif version == 4 and tables:
            backup = _backup_db(db_path, "v4")
            log.warning(
                "Migrating rent cache schema v4 to v%s (backup: %s); "
                "adding rental_term_status audit column.",
                SCHEMA_VERSION, backup,
            )
            _create_schema(conn)
        elif version < SCHEMA_VERSION:
            _create_schema(conn)
        else:
            _create_schema(conn)
        # Additive audit columns for existing v4 caches.  Existing rows keep
        # their unknown legacy semantics rather than being auto-qualified.
        observation_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(rent_observations)")
        }
        if "rental_term_status" not in observation_columns:
            conn.execute(
                "ALTER TABLE rent_observations ADD COLUMN "
                "rental_term_status TEXT NOT NULL DEFAULT 'unknown'"
            )
        listing_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(rent_project_listings)")
        }
        if "rental_term_status" not in listing_columns:
            conn.execute(
                "ALTER TABLE rent_project_listings ADD COLUMN rental_term_status TEXT"
            )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Parsing and validation
# ---------------------------------------------------------------------------

def _to_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _to_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def build_rent_url(project_name: str, page: int = 1, config: Mapping[str, Any] | None = None) -> str:
    if not project_name.strip():
        raise ValueError("project_name is required")
    return pgb.build_search_url("rent", page, freetext=project_name, config=config)


def _whole_unit_status(
    title: str, address: str = "", *, property_type: str = "",
    bedrooms: int | None = None, area_sqft: float | None = None,
) -> str:
    """Positive whole-unit evidence, never merely absence of room keywords.

    Required structured evidence: a supported residential property type, an
    integral bedroom count and a validated floor area.  Room/partial language
    overrides that evidence.
    """
    text = f"{title} {address}"
    if _ROOM_TERMS.search(text):
        return "room_or_partial"
    allowed = {
        "apartment", "condominium", "condo", "flat", "service residence",
        "serviced residence", "serviced apartment",
    }
    if (
        str(property_type or "").strip().lower() in allowed
        and bedrooms is not None
        and isinstance(bedrooms, int)
        and bedrooms >= 0
        and area_sqft is not None
        and area_sqft > 0
    ):
        return "whole"
    return "unknown"


def _rental_frequency(price_details: Mapping[str, Any], title: str, price_display: str) -> str:
    text = f"{title} {price_display}"
    if _SHORT_TERM_TERMS.search(text):
        return "short_term"
    if str(price_details.get("rental_term_status") or "").lower() == "short_term":
        return "short_term"
    # A monthly frequency must be explicit on the advertisement; the search
    # endpoint's default is not sufficient evidence for a qualified
    # long-term estimate.
    if re.search(r"(?i)/\s*(?:mo|month)\b|per\s+month|monthly|/\s*月|月租", text):
        return "monthly"
    frequency = str(price_details.get("payment_frequency") or "").lower()
    if frequency in {"daily", "weekly", "nightly"}:
        return "short_term"
    if frequency == "monthly" and bool(
        price_details.get("payment_frequency_explicit")
    ):
        return "monthly"
    return "unknown"


def _furnishing_status(text: str) -> str:
    for label, pattern in _FURNISHING_TERMS:
        if pattern.search(text):
            return label
    return "unknown"


def _layout_type(title: str, features: Mapping[str, Any]) -> str:
    text = title.lower()
    for token, label in (
        ("dual key", "dual_key"), ("dual-key", "dual_key"),
        ("duplex", "duplex"), ("penthouse", "penthouse"),
        ("soho", "soho"), ("studio", "studio"),
    ):
        if token in text:
            return label
    bedrooms = features.get("bedrooms")
    if bedrooms == 0:
        return "studio"
    return "standard"


def _photo_hash(listing_data: Mapping[str, Any]) -> str:
    photos = listing_data.get("photos") or listing_data.get("images") or []
    if not isinstance(photos, list):
        return ""
    urls = []
    for photo in photos:
        if isinstance(photo, Mapping):
            url = photo.get("url") or photo.get("src") or photo.get("large")
            if url:
                urls.append(str(url))
        elif isinstance(photo, str):
            urls.append(photo)
    if not urls:
        return ""
    return __import__("hashlib").sha1("|".join(sorted(urls)).encode("utf-8")).hexdigest()[:20]


def _agent_identifier(listing_data: Mapping[str, Any]) -> str:
    agent = listing_data.get("agent") or {}
    if not isinstance(agent, Mapping):
        return ""
    license_id = str(agent.get("license") or agent.get("licenseNumber") or "").strip()
    if license_id:
        return f"license:{license_id.lower()}"
    name = str(agent.get("name") or "").strip()
    agency = str(agent.get("agencyName") or agent.get("agency") or "").strip()
    if name or agency:
        return f"name:{(name + '|' + agency).lower()}"
    return ""


def parse_listing_card(
    listing_entry: dict, *, source_query: str = "",
    config: Mapping[str, Any] | None = None,
    observed_at: str | None = None,
) -> dict | None:
    """Extract a validated rental observation from one ``listingsData`` entry."""
    try:
        listing_data = listing_entry.get("listingData", {}) or {}
        listing_id = listing_data.get("id")
        if not listing_id:
            return None

        type_code = pgb.listing_type_code(listing_entry)
        if type_code and str(type_code).upper() != "RENT":
            return None

        price_details = pgb.parse_price_details(
            listing_entry, listing_purpose="rent",
            config=config, observed_at=observed_at,
        )
        if price_details.get("price_semantic_status") != "SUPPORTED":
            return None
        rent = _to_float(price_details.get("price"))
        if rent is None or not (MIN_MONTHLY_RENT <= rent <= MAX_MONTHLY_RENT):
            return None

        features = pgb.parse_listing_features(listing_data.get("listingFeatures"))
        bedroom_data = pgb.parse_bedroom_text(
            listing_data.get("bedrooms")
            if listing_data.get("bedrooms") not in (None, "")
            else features.get("bedrooms_raw", features.get("bedrooms"))
        )
        if listing_data.get("bedrooms") not in (None, "") and _to_int(listing_data.get("bedrooms")) is not None:
            bedrooms = _to_int(listing_data.get("bedrooms"))
            if bedrooms is not None and bedrooms >= 0:
                bedroom_data = {
                    "bedrooms": bedrooms,
                    "bedrooms_raw": str(listing_data.get("bedrooms")),
                    "bedrooms_status": "studio" if bedrooms == 0 else "known",
                }
        bedrooms = bedroom_data.get("bedrooms")
        if bedrooms is not None and not (0 <= bedrooms <= 12):
            return None
        bathrooms = _to_int(
            listing_data.get("bathrooms")
            if listing_data.get("bathrooms") is not None
            else features.get("bathrooms")
        )

        area = pgb.parse_area_text(
            # Prefer the human-readable feature text because it carries the
            # measurement unit; structured floorArea is usually sqft but its
            # unit is not always explicit.
            " ".join(
                str(item.get("text") or "")
                for item in pgb.flatten_features(listing_data.get("listingFeatures"))
                if "area" in str(item.get("dataAutomationId") or "").lower()
            )
        )
        structured_area = _to_float(listing_data.get("floorArea"))
        if area["area_sqft"] is None and structured_area and area["area_source_value"]:
            # Same numeric value in the structured field inherits the textual
            # unit; otherwise the unit is unresolved.
            if abs(structured_area - float(area["area_source_value"])) <= max(
                1.0, float(area["area_source_value"]) * 0.02
            ):
                area["area_sqft"] = (
                    structured_area * pgb.SQFT_PER_SQM
                    if area["area_unit_status"] == "sqm_converted"
                    else structured_area
                )
        if area["area_sqft"] is None and structured_area and not features.get("area_source_value"):
            # Retain the raw structured value, but without a unit it remains
            # unresolved and cannot be used for compatible matching.
            area["area_source_value"] = structured_area
            area["area_unit_status"] = "unknown"
        area_sqft = area["area_sqft"]
        if area_sqft is not None and not (MIN_AREA_SQFT <= area_sqft <= MAX_AREA_SQFT):
            area_sqft = None
            area["area_unit_status"] = "out_of_range"
        if area_sqft and area_sqft > 0:
            rent_psf = rent / area_sqft
            if not (MIN_RENT_PSF <= rent_psf <= MAX_RENT_PSF):
                return None

        additional = listing_data.get("additionalData", {}) or {}
        project_title = str(listing_data.get("localizedTitle") or "").strip()
        address = listing_data.get("fullAddress", "") or ""
        url = listing_data.get("url", "") or ""
        property_data = listing_data.get("property", {}) or {}
        region = str(additional.get("regionText") or "").strip()
        property_type = (
            features.get("property_type")
            or property_data.get("subTypeText")
            or ""
        )
        title_and_desc = " ".join(str(value or "") for value in (
            listing_data.get("localizedTitle"),
            listing_data.get("propertyName"),
            listing_data.get("description"),
        ))
        rental_term_status = str(
            price_details.get("rental_term_status") or "unknown"
        )
        whole_status = _whole_unit_status(
            title_and_desc, address, property_type=property_type,
            bedrooms=bedrooms, area_sqft=area_sqft,
        )
        frequency = _rental_frequency(
            price_details, title_and_desc,
            str(price_details.get("raw_price_display") or ""),
        )
        layout = _layout_type(title_and_desc, features)
        agent_identifier = _agent_identifier(listing_data)
        photo_hash = _photo_hash(listing_data)
        unit_token = identity.extract_unit_token(title_and_desc, address)
        canonical_rent_unit_id = (
            identity.canonical_unit_id(
                identity.canonical_project_id(project_title, region),
                bedrooms, bathrooms, area_sqft, rent,
                listing_id=listing_id, unit_token=unit_token,
            )
            if unit_token or photo_hash
            else f"listing-{listing_id}"
        )
        if photo_hash and not unit_token:
            canonical_rent_unit_id = "photo-" + photo_hash

        return {
            "id": listing_id,
            "rent": float(rent),
            "bedrooms": bedrooms,
            "bedrooms_raw": bedroom_data.get("bedrooms_raw", ""),
            "bedrooms_status": bedroom_data.get("bedrooms_status", "unknown"),
            "bathrooms": bathrooms,
            "area_sqft": area_sqft,
            "area_source_value": area.get("area_source_value"),
            "area_source_unit": area.get("area_source_unit", ""),
            "area_unit_status": area.get("area_unit_status", "unknown"),
            "project_title": project_title,
            "property_type": property_type,
            "layout_type": layout,
            "whole_unit_status": whole_status,
            "rental_frequency": frequency,
            "rental_term_status": rental_term_status,
            "furnishing_status": _furnishing_status(title_and_desc),
            "agent_identifier": agent_identifier,
            "address": address,
            "district": additional.get("districtText", "") or "",
            "region": region,
            "url": url,
            "source_query": source_query,
            "photo_hash": photo_hash,
            "unit_token": unit_token,
            "canonical_rent_unit_id": canonical_rent_unit_id,
            "price_details": price_details,
            "source_evidence": json.dumps({
                "listing_title": project_title,
                "url": url,
                "price_primary": price_details.get("raw_price_primary"),
                "price_display": price_details.get("raw_price_display"),
                "price_semantic_type": price_details.get("price_semantic_type"),
                "price_semantic_status": price_details.get("price_semantic_status"),
                "rental_term_status": rental_term_status,
                "payment_frequency_explicit": price_details.get(
                    "payment_frequency_explicit"
                ),
                "source_payload_hash": price_details.get("source_payload_hash"),
                "observed_at": observed_at or utc_now(),
            }, ensure_ascii=False, separators=(",", ":")),
        }
    except Exception as exc:  # parsing failure must not kill the whole page
        log.warning("Failed to parse rent listing: %s", exc)
        return None


def _filter_rent_outliers(listings: list[dict]) -> list[dict]:
    """Remove extreme rents within bedroom + area/layout groups.

    Small groups are not over-filtered.  The filter is an audit/display aid;
    the compatible estimator performs its own robust statistics on the
    subject-specific sample.
    """
    groups: dict[tuple, list[dict]] = {}
    for listing in listings:
        area = _to_float(listing.get("area_sqft"))
        area_bucket = int(round(area / 200.0)) if area else None
        key = (
            listing.get("bedrooms"), area_bucket,
            listing.get("layout_type") or "",
        )
        groups.setdefault(key, []).append(listing)

    kept: list[dict] = []
    for group in groups.values():
        if len(group) < 3:
            kept.extend(group)
            continue
        rents = [float(item["rent"]) for item in group]
        median_rent = statistics.median(rents)
        if median_rent <= 0:
            continue
        for item in group:
            rent = float(item["rent"])
            if 0.30 * median_rent <= rent <= 3.0 * median_rent:
                kept.append(item)
    return kept


def calculate_median_rent(project_listings: list[dict]) -> dict:
    """Legacy project-wide display statistics (liquidity, not estimation)."""
    listings = _filter_rent_outliers([
        item for item in project_listings
        if item.get("rent") and float(item["rent"]) > 0
    ])

    by_bedroom: dict[int | None, list[dict]] = {}
    for listing in listings:
        by_bedroom.setdefault(listing.get("bedrooms"), []).append(listing)

    result: dict[Any, Any] = {}
    all_rents: list[float] = []
    all_psf: list[float] = []
    for bedrooms, group in by_bedroom.items():
        rents = [float(item["rent"]) for item in group]
        psfs = [
            float(item["rent"]) / float(item["area_sqft"])
            for item in group if item.get("area_sqft") and float(item["area_sqft"]) > 0
        ]
        all_rents.extend(rents)
        all_psf.extend(psfs)
        if bedrooms is not None:
            result[str(bedrooms)] = {
                "median_rent": round(statistics.median(rents), 2),
                "count": len(rents),
                "median_rent_psf": round(statistics.median(psfs), 3) if psfs else None,
            }

    result["project_median"] = round(statistics.median(all_rents), 2) if all_rents else None
    result["project_median_rent_psf"] = round(statistics.median(all_psf), 3) if all_psf else None
    result["project_count"] = len(listings)
    return result


# ---------------------------------------------------------------------------
# Live scraping
# ---------------------------------------------------------------------------

def scrape_rent_by_project(
    project_name: str,
    scraper: cloudscraper.CloudScraper,
    *,
    delay: float = 0.5,
    max_pages: int = 2,
    config: Mapping[str, Any] | None = None,
    canonical_project_id: str | None = None,
    state: str | None = None,
) -> tuple[list[dict], dict]:
    """Search rent listings directly by project keyword.

    Location/project identity is enforced: a title that matches the project
    name but sits in a different state is not accepted.  Returns
    ``(matched_listings, metadata)``.
    """
    matched: list[dict] = []
    seen_ids: set[int] = set()
    page_count = 0
    result_count = 0
    total_pages = 1

    page = 1
    while page <= max_pages:
        url = build_rent_url(project_name, page=page, config=config)
        try:
            response = scraper.get(url, timeout=30)
        except PortalAccessRestricted:
            raise
        except Exception as exc:
            raise RentScrapeError(f"rent request failed for {project_name}: {exc}") from exc
        finally:
            if delay:
                time.sleep(delay)

        if response.status_code != 200:
            raise RentScrapeError(
                f"HTTP {response.status_code} on rent search for {project_name}"
            )

        page_data, _ = pgb.extract_page_payload(response.text)
        if not page_data:
            raise RentScrapeError(f"no __NEXT_DATA__ on rent search for {project_name}")

        page_count += 1
        result_count = max(result_count, pgb.page_result_count(page_data))
        raw_listings = pgb.page_listings(page_data)
        for entry in raw_listings:
            parsed = parse_listing_card(
                entry, source_query=project_name, config=config,
                observed_at=utc_now(),
            )
            if not parsed or parsed["id"] in seen_ids:
                continue
            if not _rental_title_matches_project(
                parsed.get("project_title", ""), project_name,
            ):
                continue
            if state and parsed.get("region") and not pgb.state_matches(
                parsed.get("region"), state,
            ):
                continue
            if canonical_project_id:
                implicit = identity.canonical_project_id(
                    parsed.get("project_title", ""), state or parsed.get("region", ""),
                )
                # Only reject an explicit mismatch when the title itself
                # matches the expected project name conservatively.
                if (
                    implicit != canonical_project_id
                    and not _rental_title_matches_project(
                        parsed.get("project_title", ""), project_name,
                    )
                ):
                    continue
            seen_ids.add(parsed["id"])
            matched.append(parsed)

        pagination = page_data.get("data", {}).get("paginationData", {}) or {}
        total_pages = _to_int(pagination.get("totalPages")) or 1
        if not raw_listings or page >= total_pages:
            break
        page += 1

    meta = {
        "page_count": page_count,
        "result_count": result_count,
        "matched_count": len(matched),
        "status": "ok",
        "message": "",
        "expected_pages": total_pages,
        "coverage_status": "COMPLETE" if page >= total_pages else "CAPPED",
    }
    return matched, meta


def _resolve_project_id(
    db_path: str, project_name: str | None, canonical_project_id: str | None,
) -> str | None:
    if canonical_project_id:
        return canonical_project_id
    if not project_name:
        return None
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT canonical_project_id FROM rent_listing_projects "
            "WHERE project_name = ?", (project_name,),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    if len(rows) == 1:
        return str(rows[0][0])
    if len(rows) > 1:
        return None
    # A zero-result search may only exist in the searches table.
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT canonical_project_id FROM rent_project_searches "
            "WHERE project_name = ?", (project_name,),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    return str(rows[0][0]) if len(rows) == 1 else None


_UNIT_ADDRESS_SUFFIX = re.compile(
    r"(?i)\b(?:unit|apt\.?|apartment|no\.?)\s+[a-z0-9][a-z0-9\-/]*"
)


def _rental_title_matches_project(title: str, project_name: str) -> bool:
    """Match a rent title to its project, ignoring an explicit unit address."""
    if pgb.project_matches(title, project_name):
        return True
    stripped = _UNIT_ADDRESS_SUFFIX.sub(" ", str(title or ""))
    return pgb.project_matches(stripped, project_name)


def replace_project_rents(
    db_path: str,
    project_name: str,
    listings: list[dict],
    *,
    searched_at: str | None = None,
    meta: Mapping[str, Any] | None = None,
    canonical_project_id: str | None = None,
    state: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict:
    """Replace observations *for this project* without reassigning listings.

    Raw rental observations are upserted by listing ID.  Project association
    is a separate many-to-many table; an existing association with another
    project is never overwritten.  If a listing matches two incompatible
    projects both associations are marked AMBIGUOUS and the observation is
    excluded from qualified statistics.
    """
    searched_at = searched_at or utc_now()
    meta = dict(meta or {})
    if canonical_project_id is None:
        region = str(state or "")
        if not region and listings:
            region = str(listings[0].get("region") or listings[0].get("district") or "")
        canonical_project_id = identity.canonical_project_id(project_name, region)
    canonical_project_id = str(canonical_project_id)
    summary = calculate_median_rent(listings)

    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                "DELETE FROM rent_listing_projects WHERE canonical_project_id = ?",
                (canonical_project_id,),
            )
            conn.execute(
                "DELETE FROM rent_project_listings WHERE canonical_project_id = ?",
                (canonical_project_id,),
            )
            conn.execute(
                "DELETE FROM rent_cache WHERE canonical_project_id = ?",
                (canonical_project_id,),
            )
            conn.execute(
                "DELETE FROM rent_project_stats WHERE canonical_project_id = ?",
                (canonical_project_id,),
            )
            for item in listings:
                listing_id = item.get("id")
                if listing_id in (None, ""):
                    continue
                price_details = item.get("price_details") or {}
                observed = str(
                    item.get("observed_at") or searched_at
                )
                canonical_rent_unit_id = item.get("canonical_rent_unit_id") or (
                    f"listing-{listing_id}"
                )
                conn.execute(
                    """INSERT INTO rent_observations
                       (listing_id, project_title, rent, bedrooms, bedrooms_raw,
                        bathrooms, area_sqft, area_source_value, area_source_unit,
                        area_unit_status, property_type, layout_type,
                        whole_unit_status, rental_frequency, rental_term_status,
                        furnishing_status,
                        agent_identifier, address, district, region, url,
                        source_query, observed_at, raw_price_primary,
                        raw_price_fallback, raw_price_display, price_field_path,
                        currency, payment_frequency, price_qualifier,
                        price_semantic_type, price_semantic_status, parser_version,
                        source_payload_hash, source_observed_at,
                        canonical_rent_unit_id, photo_hash, evidence_status,
                        source_evidence)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                               ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(listing_id) DO UPDATE SET
                        project_title=excluded.project_title,
                        rent=excluded.rent,
                        bedrooms=excluded.bedrooms,
                        bathrooms=excluded.bathrooms,
                        area_sqft=excluded.area_sqft,
                        property_type=excluded.property_type,
                        layout_type=excluded.layout_type,
                        whole_unit_status=excluded.whole_unit_status,
                        rental_frequency=excluded.rental_frequency,
                        rental_term_status=excluded.rental_term_status,
                        furnishing_status=excluded.furnishing_status,
                        agent_identifier=excluded.agent_identifier,
                        address=excluded.address,
                        district=excluded.district,
                        region=excluded.region,
                        url=excluded.url,
                        observed_at=excluded.observed_at,
                        raw_price_primary=excluded.raw_price_primary,
                        raw_price_fallback=excluded.raw_price_fallback,
                        raw_price_display=excluded.raw_price_display,
                        price_semantic_type=excluded.price_semantic_type,
                        price_semantic_status=excluded.price_semantic_status,
                        canonical_rent_unit_id=excluded.canonical_rent_unit_id,
                        evidence_status=excluded.evidence_status,
                        source_evidence=excluded.source_evidence""",
                    (
                        listing_id, item.get("project_title") or project_name,
                        item.get("rent"), item.get("bedrooms"),
                        item.get("bedrooms_raw") or str(item.get("bedrooms") or ""),
                        item.get("bathrooms"), item.get("area_sqft"),
                        item.get("area_source_value"),
                        item.get("area_source_unit") or "",
                        item.get("area_unit_status") or "unknown",
                        item.get("property_type") or "",
                        item.get("layout_type") or "standard",
                        item.get("whole_unit_status") or "unknown",
                        item.get("rental_frequency") or "unknown",
                        _stored_rental_term(item),
                        item.get("furnishing_status") or "unknown",
                        item.get("agent_identifier") or "",
                        item.get("address") or "", item.get("district") or "",
                        item.get("region") or "", item.get("url") or "",
                        item.get("source_query") or project_name, observed,
                        str(price_details.get("raw_price_primary") or ""),
                        str(price_details.get("raw_price_fallback") or ""),
                        str(price_details.get("raw_price_display") or ""),
                        str(price_details.get("price_field_path") or ""),
                        str(price_details.get("currency") or ""),
                        str(price_details.get("payment_frequency") or ""),
                        str(price_details.get("price_qualifier") or ""),
                        str(price_details.get("price_semantic_type") or ""),
                        str(price_details.get("price_semantic_status") or ""),
                        str(price_details.get("parser_version") or ""),
                        str(price_details.get("source_payload_hash") or ""),
                        str(price_details.get("source_observed_at") or ""),
                        canonical_rent_unit_id, item.get("photo_hash") or "",
                        "current", str(item.get("source_evidence") or ""),
                    ),
                )

                existing = conn.execute(
                    """SELECT canonical_project_id FROM rent_listing_projects
                       WHERE listing_id = ? AND canonical_project_id != ?""",
                    (listing_id, canonical_project_id),
                ).fetchall()
                ambiguous = bool(existing)
                if ambiguous:
                    conn.execute(
                        "UPDATE rent_listing_projects SET match_status = 'AMBIGUOUS' "
                        "WHERE listing_id = ?", (listing_id,),
                    )
                    conn.execute(
                        "UPDATE rent_observations SET identity_ambiguous = 1 "
                        "WHERE listing_id = ?", (listing_id,),
                    )
                conn.execute(
                    """INSERT INTO rent_listing_projects
                       (listing_id, canonical_project_id, project_name, match_status,
                        source_query, first_seen, last_seen)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(listing_id, canonical_project_id) DO UPDATE SET
                        match_status=excluded.match_status,
                        source_query=excluded.source_query,
                        last_seen=excluded.last_seen""",
                    (
                        listing_id, canonical_project_id, project_name,
                        "AMBIGUOUS" if ambiguous else "MATCHED",
                        item.get("source_query") or project_name,
                        observed, observed,
                    ),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO rent_project_listings
                       (canonical_project_id, project_name, listing_id, project_title,
                        rent, bedrooms, bathrooms, area_sqft, address, district,
                        region, url, source_query, scraped_at, whole_unit_status,
                        rental_frequency, rental_term_status, canonical_rent_unit_id,
                        property_type, layout_type)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        canonical_project_id, project_name, listing_id,
                        item.get("project_title") or project_name, item.get("rent"),
                        item.get("bedrooms"), item.get("bathrooms"),
                        item.get("area_sqft"), item.get("address") or "",
                        item.get("district") or "", item.get("region") or "",
                        item.get("url") or "", item.get("source_query") or project_name,
                        observed, item.get("whole_unit_status") or "unknown",
                        item.get("rental_frequency") or "unknown",
                        _stored_rental_term(item),
                        canonical_rent_unit_id, item.get("property_type") or "",
                        item.get("layout_type") or "standard",
                    ),
                )

            for key, value in summary.items():
                if key in {"project_median", "project_median_rent_psf", "project_count"}:
                    continue
                conn.execute(
                    """INSERT OR REPLACE INTO rent_cache
                       (canonical_project_id, project_name, bedrooms, median_rent,
                        listing_count, median_rent_psf, scraped_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        canonical_project_id, project_name, int(key),
                        value["median_rent"], value["count"],
                        value.get("median_rent_psf"), searched_at,
                    ),
                )

            # Project-wide counts are a liquidity proxy only and are explicitly
            # labelled as such; they are never used as estimation quality.
            conn.execute(
                """INSERT OR REPLACE INTO rent_project_stats
                   (canonical_project_id, project_name, listing_count, median_rent,
                    median_rent_psf, scraped_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    canonical_project_id, project_name, len(listings),
                    summary.get("project_median"),
                    summary.get("project_median_rent_psf"), searched_at,
                ),
            )
            conn.execute(
                """INSERT OR REPLACE INTO rent_project_searches
                   (canonical_project_id, project_name, searched_at, status,
                    page_count, result_count, matched_count, message)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    canonical_project_id, project_name, searched_at,
                    str(meta.get("status", "ok")), int(meta.get("page_count", 0)),
                    int(meta.get("result_count", 0)), len(listings),
                    str(meta.get("message", "")),
                ),
            )
    finally:
        conn.close()
    return summary


def get_project_search(
    db_path: str, project_name: str, *,
    canonical_project_id: str | None = None,
) -> dict | None:
    project_id = _resolve_project_id(db_path, project_name, canonical_project_id)
    if not project_id:
        return None
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM rent_project_searches WHERE canonical_project_id = ?",
            (project_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def project_rent_evidence_summary(
    db_path: str, canonical_project_id: str, *,
    config: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Summarise whether a project's rent cache contains usable evidence.

    A recent ``rent_project_searches`` timestamp is not evidence that the
    cached observations are usable.  This counts observations that are
    current (not legacy), whole-unit, explicitly monthly, not short-term,
    have a validated area unit, are not identity-ambiguous and are within the
    configured maximum rent age.  Used observations were previously
    indistinguishable from fresh observations because only the search
    timestamp was checked.
    """
    current = now or datetime.now(timezone.utc)
    max_age = float((config or {}).get("data_quality", {}).get("max_rent_age_days", 30))
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(row) for row in conn.execute(
            "SELECT o.* FROM rent_observations o JOIN rent_listing_projects a "
            "ON a.listing_id = o.listing_id WHERE a.canonical_project_id = ?",
            (canonical_project_id,),
        )]
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    total = len(rows)
    legacy = 0
    usable = 0
    expired = 0
    usable_units: set[str] = set()
    for row in rows:
        status = str(row.get("evidence_status") or "").lower()
        source = str(row.get("source_evidence") or "").lower()
        if status in _LEGACY_RENT_STATUSES or "legacy" in source:
            legacy += 1
        age = _age_days(row.get("observed_at"), current)
        if age is None or age > max_age:
            expired += 1
        if (
            status not in _LEGACY_RENT_STATUSES
            and "legacy" not in source
            and str(row.get("whole_unit_status") or "").lower() == "whole"
            and str(row.get("rental_frequency") or "").lower() == "monthly"
            and str(row.get("rental_term_status") or "").lower()
            not in {"short_term", "short-term", "unknown", ""}
            and str(row.get("area_unit_status") or "").lower()
            in _VALID_RENT_AREA_UNITS
            and str(row.get("identity_ambiguous") or "0") not in {"1", "true", "True"}
            and age is not None and age <= max_age
        ):
            usable += 1
            usable_units.add(
                str(row.get("canonical_rent_unit_id") or row.get("listing_id"))
            )
    return {
        "total_observations": total,
        "legacy_unverified_observations": legacy,
        "usable_observations": usable,
        "usable_units": len(usable_units),
        "expired_observations": expired,
    }


def is_project_rent_search_fresh(
    db_path: str,
    project_name: str,
    ttl_days: int = 31,
    *,
    now: datetime | None = None,
    canonical_project_id: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> bool:
    """True when a *successful fresh rental search* covers this project.

    This is collection/search coverage only.  It deliberately says nothing
    about whether the returned advertisements are usable or compatible
    rental evidence: a successful search with zero results or only
    low-quality advertisements completed the collection attempt, while its
    evidence sufficiency is reported separately (``is_project_rent_fresh``).
    """
    search = get_project_search(
        db_path, project_name, canonical_project_id=canonical_project_id,
    )
    if not search or search.get("status") != "ok":
        return False
    searched_at = _parse_iso(search.get("searched_at"))
    if not searched_at:
        return False
    now = now or datetime.now(timezone.utc)
    if now - searched_at < timedelta(0):
        return False
    max_age = float(
        (config or {}).get("data_quality", {}).get("max_rent_age_days", 30)
    )
    effective_ttl = (
        min(float(ttl_days), max_age) if config is not None else float(ttl_days)
    )
    if now - searched_at > timedelta(days=effective_ttl):
        return False
    project_id = str(
        search.get("canonical_project_id") or canonical_project_id or ""
    )
    return bool(project_id)


def is_project_rent_fresh(
    db_path: str,
    project_name: str,
    ttl_days: int = 31,
    *,
    now: datetime | None = None,
    canonical_project_id: str | None = None,
    config: Mapping[str, Any] | None = None,
    state_db: str | None = None,
) -> bool:
    """True only when a recent search is backed by usable evidence.

    The search timestamp alone cannot prove that cached rent observations
    still qualify: a ``legacy_v2_unverified`` cache can be seconds old and be
    wholly unusable.  The TTL is additionally clamped to
    ``data_quality.max_rent_age_days`` so the 31-day cache TTL can never
    outlive a 30-day evidence age.
    """
    search = get_project_search(
        db_path, project_name, canonical_project_id=canonical_project_id,
    )
    if not search or search.get("status") != "ok":
        return False
    searched_at = _parse_iso(search.get("searched_at"))
    if not searched_at:
        return False
    now = now or datetime.now(timezone.utc)
    if now - searched_at < timedelta(0):
        return False
    max_age = float((config or {}).get("data_quality", {}).get("max_rent_age_days", 30))
    effective_ttl = min(float(ttl_days), max_age) if config is not None else float(ttl_days)
    if now - searched_at > timedelta(days=effective_ttl):
        return False
    project_id = str(
        search.get("canonical_project_id") or canonical_project_id or ""
    )
    if not project_id:
        return False
    evidence = project_rent_evidence_summary(
        db_path, project_id, config=config, now=now,
    )
    observations = int(evidence["total_observations"])
    usable = int(evidence["usable_observations"])
    if observations == 0:
        # A confirmable zero-result search is still fresh.  A search whose
        # recorded matched_count says there were observations but none can be
        # found is not (corrupt/missing evidence).
        return int(search.get("matched_count") or 0) == 0
    if usable == 0:
        return False
    if state_db and config is not None:
        # A project can have usable observations in one segment while the
        # promising sale segment still lacks compatible coverage.  Coverage
        # is evaluated by the caller's segment-shortage helper because it
        # needs the sale snapshot; see scraper._project_rent_segment_shortage.
        pass
    return True


# ---------------------------------------------------------------------------
# Subject-aware compatible lookup
# ---------------------------------------------------------------------------

def _subject_spec(
    subject: Mapping[str, Any] | None,
    *, bedrooms: Any = None, area_sqft: Any = None,
    property_type: Any = None, layout_type: Any = None,
    canonical_project_id: Any = None,
) -> dict[str, Any]:
    source = dict(subject or {})
    if bedrooms is not None:
        source["bedrooms"] = bedrooms
    if area_sqft is not None:
        source["area_sqft"] = area_sqft
    if property_type is not None:
        source["property_type"] = property_type
    if layout_type is not None:
        source["layout_type"] = layout_type
    if canonical_project_id is not None:
        source["canonical_project_id"] = canonical_project_id
    bed = _to_float(source.get("bedrooms"))
    area = _to_float(source.get("area_sqft"))
    return {
        "canonical_project_id": str(source.get("canonical_project_id") or ""),
        "bedrooms": None if bed is None else int(bed),
        "area_sqft": area,
        "property_class": segments.property_class(source),
        "layout_type": segments.layout_type(source),
    }


def _coefficient_of_variation(values: list[float]) -> float | None:
    if len(values) < 2:
        return 0.0
    mean = statistics.fmean(values)
    if mean == 0:
        return None
    return round(statistics.pstdev(values) / mean, 4)


def _rental_term_status(observations: list[Mapping[str, Any]]) -> str:
    statuses = {
        str(item.get("rental_term_status") or "").lower()
        for item in observations
    }
    if "short_term" in statuses:
        return "short_term"
    if "long_term" in statuses:
        return "long_term"
    if statuses - {"", "unknown"}:
        return "standard_monthly_unconfirmed"
    return "unknown"


class RentLookup:
    """Preloaded, subject-aware lookup of compatible rental estimates."""

    def __init__(
        self,
        db_path: str,
        min_psf_comparables: int = 3,
        max_psf_fallback_bedrooms: int = 3,
        *,
        config: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ):
        # Legacy constructor arguments are retained for callers; project-wide
        # PSF fallback is not a qualified estimate in v3.1.
        self.min_psf_comparables = int(min_psf_comparables)
        self.max_psf_fallback_bedrooms = int(max_psf_fallback_bedrooms)
        self.config = dict(config or {})
        self.now = now
        self.observations: list[dict[str, Any]] = []
        self.by_project: dict[str, list[dict[str, Any]]] = {}
        self.name_to_projects: dict[str, set[str]] = {}
        self.ambiguous_listings: set[str] = set()
        self.stats: dict[str, dict[str, Any]] = {}
        self.legacy_by_name: dict[tuple[str, int], dict[str, Any]] = {}

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            assoc = conn.execute(
                "SELECT listing_id, canonical_project_id, project_name, match_status "
                "FROM rent_listing_projects"
            ).fetchall()
            listing_projects: dict[str, set[str]] = {}
            listing_names: dict[str, str] = {}
            for row in assoc:
                listing_id = str(row["listing_id"])
                project_id = str(row["canonical_project_id"])
                if row["match_status"] != "MATCHED":
                    self.ambiguous_listings.add(listing_id)
                listing_projects.setdefault(listing_id, set()).add(project_id)
                listing_names[listing_id] = str(row["project_name"] or "")
                self.name_to_projects.setdefault(
                    str(row["project_name"] or ""), set()
                ).add(project_id)
            for row in conn.execute("SELECT * FROM rent_observations"):
                data = dict(row)
                listing_id = str(data.get("listing_id"))
                projects = listing_projects.get(listing_id, set())
                if data.get("identity_ambiguous") or listing_id in self.ambiguous_listings:
                    self.ambiguous_listings.add(listing_id)
                    continue
                if len(projects) != 1:
                    # A listing associated with multiple incompatible projects
                    # cannot be assigned safely.
                    if len(projects) > 1:
                        self.ambiguous_listings.add(listing_id)
                    continue
                project_id = next(iter(projects))
                data["canonical_project_id"] = project_id
                data["project_name"] = listing_names.get(listing_id, "")
                self.observations.append(data)
                self.by_project.setdefault(project_id, []).append(data)
            for row in conn.execute(
                "SELECT * FROM rent_project_stats"
            ):
                self.stats[str(row["canonical_project_id"])] = dict(row)
            for row in conn.execute(
                "SELECT canonical_project_id, project_name, bedrooms, median_rent, "
                "listing_count, median_rent_psf, scraped_at FROM rent_cache "
                "WHERE bedrooms >= 0"
            ):
                self.legacy_by_name[
                    (str(row["project_name"] or ""), int(row["bedrooms"]))
                ] = dict(row)
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

    # -- identity resolution -------------------------------------------------
    def resolve_project_id(
        self, project_name: str | None, canonical_project_id: str | None,
    ) -> tuple[str | None, str]:
        if canonical_project_id:
            return str(canonical_project_id), ""
        if not project_name:
            return None, "project_identity_missing"
        projects = self.name_to_projects.get(project_name, set())
        if len(projects) == 1:
            return next(iter(projects)), ""
        if len(projects) > 1:
            return None, "project_identity_ambiguous"
        return None, "project_identity_not_found"

    # -- compatible matching -------------------------------------------------
    def _config_value(self, config: Mapping[str, Any] | None) -> Mapping[str, Any]:
        return config if config is not None else self.config

    def lookup_compatible(
        self,
        project_name: str | None = None,
        bedrooms: Any = None,
        area_sqft: Any = None,
        *,
        canonical_project_id: str | None = None,
        property_type: Any = None,
        layout_type: Any = None,
        subject: Mapping[str, Any] | None = None,
        config: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        cfg = self._config_value(config)
        rcfg = cfg.get("rent_matching", {})
        dq = cfg.get("data_quality", {})
        rent_cfg = cfg.get("rent", {})
        area_tol = float(rcfg.get("area_tolerance_pct", 20.0)) / 100.0
        indicative_tol = float(
            rcfg.get("indicative_area_tolerance_pct", 30.0)
        ) / 100.0
        min_medium = int(rcfg.get("min_medium_confidence_comps", 3))
        min_high = int(rcfg.get("min_high_confidence_comps", 5))
        disagreement_limit = float(rcfg.get("estimator_disagreement_pct", 15.0))
        require_whole = bool(rcfg.get("require_whole_unit", True))
        require_monthly = bool(rcfg.get("require_long_term_monthly_rent", True))
        max_rent_age = float(dq.get("max_rent_age_days", 30))
        haircut = float(rent_cfg.get("achieved_haircut_percent", 5.0))
        current = now or self.now or datetime.now(timezone.utc)

        spec = _subject_spec(
            subject, bedrooms=bedrooms, area_sqft=area_sqft,
            property_type=property_type, layout_type=layout_type,
            canonical_project_id=canonical_project_id,
        )
        project_id, identity_reason = self.resolve_project_id(
            project_name, spec.get("canonical_project_id"),
        )
        empty = self._empty_result(project_id, identity_reason, haircut)
        if not project_id:
            return empty
        observations = self.by_project.get(project_id, [])
        if not observations:
            empty["rent_exclusion_reason"] = NO_PROJECT_RENT_OBSERVATIONS
            empty["rent_exclusion_codes"] = [NO_PROJECT_RENT_OBSERVATIONS]
            empty["rent_evidence_gap_codes"] = [NO_PROJECT_RENT_OBSERVATIONS]
            empty["rent_evidence_gaps"] = f"{NO_PROJECT_RENT_OBSERVATIONS}:1"
            return empty

        exclusion_counts: dict[str, int] = {}
        evidence_gap_counts: dict[str, int] = {}
        nonblocking_gaps = {RENTAL_TERM_UNKNOWN, AREA_UNIT_UNKNOWN}

        def _exclude(reasons: Iterable[str]) -> None:
            for reason in reasons:
                exclusion_counts[reason] = exclusion_counts.get(reason, 0) + 1
                evidence_gap_counts[reason] = evidence_gap_counts.get(reason, 0) + 1

        matched_ads: list[dict[str, Any]] = []
        for obs in observations:
            reasons = _observation_exclusion_reasons(
                obs, spec, area_tol=area_tol, max_rent_age=max_rent_age,
                current=current, require_whole=require_whole,
                require_monthly=require_monthly,
            )
            for reason in reasons:
                evidence_gap_counts[reason] = evidence_gap_counts.get(reason, 0) + 1
            blocking = [reason for reason in reasons if reason not in nonblocking_gaps]
            if blocking:
                _exclude(blocking)
                continue
            matched_ads.append(obs)

        # Independent unit selection: latest advertisement per physical unit.
        by_unit: dict[str, list[dict[str, Any]]] = {}
        for obs in matched_ads:
            unit_key = str(
                obs.get("canonical_rent_unit_id")
                or f"listing-{obs.get('listing_id')}"
            )
            by_unit.setdefault(unit_key, []).append(obs)
        independent: list[dict[str, Any]] = []
        for unit_key in sorted(by_unit):
            group = sorted(
                by_unit[unit_key],
                key=lambda item: (
                    -(evidence_recency(item)),
                    str(item.get("listing_id") or ""),
                ),
            )
            independent.append(group[0])

        rents = [float(item["rent"]) for item in independent]
        psf_values = [
            float(item["rent"]) / float(item["area_sqft"])
            for item in independent
            if _to_float(item.get("area_sqft"))
        ]
        direct_median = statistics.median(rents) if rents else None
        psf_median = statistics.median(psf_values) if psf_values else None
        area_adjusted = (
            psf_median * float(spec["area_sqft"])
            if psf_median and spec["area_sqft"] else None
        )
        disagreement = False
        estimated_asking: float | None = None
        basis = "none"
        if direct_median and area_adjusted:
            spread = abs(direct_median - area_adjusted) / max(
                direct_median, area_adjusted, 1e-9
            ) * 100.0
            disagreement = spread > disagreement_limit
            estimated_asking = min(direct_median, area_adjusted)
            basis = (
                "conservative_compatible" if disagreement
                else "compatible_direct_median"
            )
        elif direct_median:
            estimated_asking = direct_median
            basis = "compatible_direct_median"
        elif area_adjusted:
            estimated_asking = area_adjusted
            basis = "compatible_area_psf"

        count = len(independent)
        if count >= min_high:
            confidence = "high"
        elif count >= min_medium:
            confidence = "medium"
        elif count == 2:
            confidence = "low"
        elif count == 1:
            confidence = "indicative"
        else:
            confidence = "none"

        estimated_contract = (
            round(estimated_asking * (1.0 - haircut / 100.0), 2)
            if estimated_asking is not None else None
        )
        eligible = bool(
            confidence in {"medium", "high"}
            and estimated_contract is not None
            and count >= min_medium
        )

        # Indicative expanded-area and cross-bedroom estimates are retained
        # separately.  They never become qualified financial estimates.
        expanded = self._indicative_metrics(
            observations, spec, indicative_tol, max_rent_age, current,
            require_whole=require_whole, require_monthly=require_monthly,
            same_bedroom=True,
        )
        cross_bedroom = self._indicative_metrics(
            observations, spec, indicative_tol, max_rent_age, current,
            require_whole=require_whole, require_monthly=require_monthly,
            same_bedroom=False,
        )

        ages = [_age_days(item.get("observed_at"), current) for item in independent]
        ages = [age for age in ages if age is not None]
        areas = [
            _to_float(item.get("area_sqft")) for item in independent
            if _to_float(item.get("area_sqft"))
        ]
        layout_unknown = sum(
            1 for item in independent
            if str(item.get("layout_type") or "unknown").lower() in {"", "unknown"}
        )
        furnishing_unknown = sum(
            1 for item in independent
            if str(item.get("furnishing_status") or "unknown").lower()
            in {"", "unknown"}
        )
        property_type_unknown = sum(
            1 for item in independent
            if not str(item.get("property_type") or "").strip()
        )
        exclusion_codes = sorted(exclusion_counts)
        if not matched_ads:
            exclusion_counts[NO_COMPATIBLE_SEGMENT_RENTS] = max(
                1, exclusion_counts.get(NO_COMPATIBLE_SEGMENT_RENTS, 0),
            )
            evidence_gap_counts[NO_COMPATIBLE_SEGMENT_RENTS] = max(
                1, evidence_gap_counts.get(NO_COMPATIBLE_SEGMENT_RENTS, 0),
            )
            exclusion_codes = sorted(exclusion_counts)
        result = {
            "canonical_project_id": project_id,
            "monthly_rent": estimated_contract if eligible else None,
            "raw_median_asking_rent": round(direct_median, 2) if direct_median else None,
            "estimated_asking_rent": round(estimated_asking, 2) if estimated_asking else None,
            "estimated_contract_rent": estimated_contract if eligible else None,
            "indicative_estimated_contract_rent": (
                estimated_contract if not eligible and estimated_contract is not None
                else None
            ),
            "rent_haircut_pct": haircut,
            "rent_source": (
                f"{spec['canonical_project_id'] or project_name or ''} compatible "
                f"{spec['bedrooms']}BR {spec['area_sqft'] or '?'} sqft sample "
                f"(n={count}); basis={basis}"
            ),
            "rent_basis": basis,
            "rent_confidence": confidence,
            "rent_sample_count": count,
            "compatible_rent_count": len(matched_ads),
            "independent_rent_count": count,
            "rent_psf": round(psf_median, 4) if psf_median else None,
            "area_adjusted_asking_rent": (
                round(area_adjusted, 2) if area_adjusted else None
            ),
            "estimator_disagreement": disagreement,
            "estimator_disagreement_pct": (
                round(
                    abs(direct_median - area_adjusted)
                    / max(direct_median, area_adjusted, 1e-9) * 100.0, 2,
                )
                if direct_median and area_adjusted else None
            ),
            "rent_estimate_eligible": eligible,
            "rent_exclusion_reason": "; ".join(
                f"{key}:{value}" for key, value in sorted(exclusion_counts.items())
            ),
            "rent_exclusion_codes": exclusion_codes,
            "rent_evidence_gap_codes": sorted(evidence_gap_counts),
            "rent_evidence_gaps": "; ".join(
                f"{key}:{value}"
                for key, value in sorted(evidence_gap_counts.items())
            ),
            "matched_rent_listing_ids": sorted(
                str(item.get("listing_id") or "") for item in independent
            ),
            "matched_rent_unit_ids": sorted(
                str(item.get("canonical_rent_unit_id") or item.get("listing_id"))
                for item in independent
            ),
            "matched_area_min": round(min(areas), 2) if areas else None,
            "matched_area_max": round(max(areas), 2) if areas else None,
            "matched_bedrooms": sorted({
                str(item.get("bedrooms")) for item in independent
            }),
            "rental_frequency": "monthly" if independent else "unknown",
            "rental_term_status": _rental_term_status(independent),
            "rental_tenancy_evidence": "not_established_from_advertisement",
            "rent_dispersion": _coefficient_of_variation(rents),
            "rent_dispersion_basis": "coefficient_of_variation_asking_rent",
            "rent_observation_age": round(max(ages), 2) if ages else None,
            "rent_data_as_of": max(
                (str(item.get("observed_at") or "") for item in independent),
                default="",
            ),
            "matched_rent_observations": [
                {
                    "listing_id": item.get("listing_id"),
                    "canonical_rent_unit_id": item.get("canonical_rent_unit_id"),
                    "rent": item.get("rent"),
                    "area_sqft": item.get("area_sqft"),
                    "bedrooms": item.get("bedrooms"),
                    "whole_unit_status": item.get("whole_unit_status"),
                    "rental_frequency": item.get("rental_frequency"),
                    "rental_term_status": item.get("rental_term_status"),
                    "layout_type": item.get("layout_type"),
                    "furnishing_status": item.get("furnishing_status"),
                    "property_type": item.get("property_type"),
                    "observed_at": item.get("observed_at"),
                    "agent_identifier": item.get("agent_identifier"),
                    "source_evidence": item.get("source_evidence"),
                }
                for item in independent
            ],
            "layout_unknown_count": layout_unknown,
            "furnishing_unknown_count": furnishing_unknown,
            "property_type_unknown_count": property_type_unknown,
            "layout_assumption_disclosed": bool(
                layout_unknown or furnishing_unknown or property_type_unknown
            ),
            "indicative_area_expanded_asking_rent": expanded.get("asking_rent"),
            "indicative_area_expanded_count": expanded.get("count", 0),
            "indicative_area_expanded_confidence": expanded.get("confidence"),
            "cross_bedroom_indicative_asking_rent": cross_bedroom.get("asking_rent"),
            "cross_bedroom_indicative_count": cross_bedroom.get("count", 0),
            "cross_bedroom_indicative_confidence": cross_bedroom.get("confidence"),
            "cross_bedroom_indicative_rank_eligible": bool(
                rcfg.get("cross_bedroom_fallback_rank_eligible", False)
            ),
        }
        # The cross-bedroom fallback is disabled by default.  When an operator
        # explicitly enables it, the estimate is promoted only with the same
        # confidence count and is still labelled as a cross-bedroom fallback.
        if (
            bool(rcfg.get("cross_bedroom_fallback_rank_eligible", False))
            and not result["rent_estimate_eligible"]
            and cross_bedroom.get("asking_rent") is not None
            and int(cross_bedroom.get("count") or 0) >= min_medium
            and str(cross_bedroom.get("confidence") or "") in {"medium", "high"}
        ):
            cross_asking = float(cross_bedroom["asking_rent"])
            cross_contract = round(cross_asking * (1.0 - haircut / 100.0), 2)
            result.update({
                "monthly_rent": cross_contract,
                "raw_median_asking_rent": round(cross_asking, 2),
                "estimated_asking_rent": round(cross_asking, 2),
                "estimated_contract_rent": cross_contract,
                "indicative_estimated_contract_rent": None,
                "rent_basis": "cross_bedroom_indicative_fallback",
                "rent_confidence": cross_bedroom.get("confidence"),
                "rent_sample_count": int(cross_bedroom.get("count") or 0),
                "compatible_rent_count": int(cross_bedroom.get("count") or 0),
                "independent_rent_count": int(cross_bedroom.get("count") or 0),
                "rent_estimate_eligible": True,
                "matched_rent_listing_ids": cross_bedroom.get("listing_ids", []),
                "matched_rent_unit_ids": cross_bedroom.get("unit_ids", []),
                "rent_exclusion_reason": (
                    (result.get("rent_exclusion_reason") or "")
                    + "; cross_bedroom_fallback_explicitly_enabled"
                ).strip("; "),
                "rent_source": (
                    result.get("rent_source", "")
                    + " CROSS-BEDROOM INDICATIVE FALLBACK (explicitly enabled)"
                ).strip(),
            })
        return result

    def _empty_result(
        self, project_id: str | None, identity_reason: str, haircut: float,
    ) -> dict[str, Any]:
        return {
            "canonical_project_id": project_id or "",
            "monthly_rent": None,
            "raw_median_asking_rent": None,
            "estimated_asking_rent": None,
            "estimated_contract_rent": None,
            "indicative_estimated_contract_rent": None,
            "rent_haircut_pct": haircut,
            "rent_source": "no compatible rent data",
            "rent_basis": "none",
            "rent_confidence": "none",
            "rent_sample_count": 0,
            "compatible_rent_count": 0,
            "independent_rent_count": 0,
            "rent_psf": None,
            "area_adjusted_asking_rent": None,
            "estimator_disagreement": False,
            "estimator_disagreement_pct": None,
            "rent_estimate_eligible": False,
            "rent_exclusion_reason": identity_reason or "no_compatible_rental_evidence",
            "rent_exclusion_codes": (
                [identity_reason] if identity_reason
                else [NO_COMPATIBLE_SEGMENT_RENTS]
            ),
            "rent_evidence_gap_codes": (
                [identity_reason] if identity_reason
                else [NO_COMPATIBLE_SEGMENT_RENTS]
            ),
            "rent_evidence_gaps": (
                f"{identity_reason}:1" if identity_reason
                else f"{NO_COMPATIBLE_SEGMENT_RENTS}:1"
            ),
            "matched_rent_listing_ids": [],
            "matched_rent_unit_ids": [],
            "matched_area_min": None,
            "matched_area_max": None,
            "matched_bedrooms": [],
            "rent_dispersion": None,
            "rent_dispersion_basis": "coefficient_of_variation_asking_rent",
            "rent_observation_age": None,
            "rent_data_as_of": "",
            "matched_rent_observations": [],
            "layout_unknown_count": 0,
            "furnishing_unknown_count": 0,
            "property_type_unknown_count": 0,
            "layout_assumption_disclosed": False,
            "indicative_area_expanded_asking_rent": None,
            "indicative_area_expanded_count": 0,
            "indicative_area_expanded_confidence": "none",
            "cross_bedroom_indicative_asking_rent": None,
            "cross_bedroom_indicative_count": 0,
            "cross_bedroom_indicative_confidence": "none",
            "cross_bedroom_indicative_rank_eligible": False,
        }

    def _indicative_metrics(
        self,
        observations: list[dict[str, Any]],
        spec: Mapping[str, Any],
        tolerance: float,
        max_age: float,
        now: datetime,
        *, require_whole: bool, require_monthly: bool, same_bedroom: bool,
    ) -> dict[str, Any]:
        sample: list[dict[str, Any]] = []
        for obs in observations:
            if require_whole and str(obs.get("whole_unit_status") or "unknown") != "whole":
                continue
            if require_monthly and str(obs.get("rental_frequency") or "unknown") != "monthly":
                continue
            obs_beds = _to_float(obs.get("bedrooms"))
            if same_bedroom:
                if spec.get("bedrooms") is None or obs_beds is None or int(obs_beds) != int(spec["bedrooms"]):
                    continue
            obs_area = _to_float(obs.get("area_sqft"))
            subject_area = spec.get("area_sqft")
            if not obs_area or not subject_area:
                continue
            if abs(obs_area - subject_area) > subject_area * tolerance + 1e-9:
                continue
            age = _age_days(obs.get("observed_at"), now)
            if age is None or age > max_age:
                continue
            sample.append(obs)
        # independent units
        units: dict[str, dict[str, Any]] = {}
        for obs in sample:
            key = str(obs.get("canonical_rent_unit_id") or f"listing-{obs.get('listing_id')}")
            units.setdefault(key, obs)
        values = list(units.values())
        if not values:
            return {
                "asking_rent": None, "count": 0, "confidence": "none",
                "unit_ids": [], "listing_ids": [],
            }
        rents = [float(item["rent"]) for item in values]
        count = len(rents)
        confidence = (
            "high" if count >= int(self.config.get("rent_matching", {}).get(
                "min_high_confidence_comps", 5
            ))
            else "medium" if count >= int(self.config.get("rent_matching", {}).get(
                "min_medium_confidence_comps", 3
            ))
            else "low" if count == 2 else "indicative"
        )
        return {
            "asking_rent": round(statistics.median(rents), 2),
            "count": count,
            "confidence": confidence,
            "unit_ids": sorted(units),
            "listing_ids": sorted(
                str(item.get("listing_id") or "") for item in values
            ),
        }

    # -- legacy signature ----------------------------------------------------
    def lookup(
        self, project_name: str, bedrooms: int | None, area_sqft: float | None,
        *, canonical_project_id: str | None = None,
        property_type: str | None = None, layout_type: str | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> dict:
        """Subject-aware lookup using the historical positional signature."""
        return self.lookup_compatible(
            project_name, bedrooms, area_sqft,
            canonical_project_id=canonical_project_id,
            property_type=property_type, layout_type=layout_type,
            config=config,
        )


def evidence_recency(observation: Mapping[str, Any]) -> float:
    parsed = _parse_iso(observation.get("observed_at"))
    return parsed.timestamp() if parsed else 0.0


def get_rent_for_sale_listing(
    project_name: str,
    bedrooms: int | None,
    db_path: str,
    config: Mapping[str, Any] | None = None,
    sale_area_sqft: float | None = None,
    *,
    canonical_project_id: str | None = None,
    property_type: str | None = None,
    layout_type: str | None = None,
) -> tuple[float | None, str]:
    """Backward-compatible helper returning the qualified monthly rent."""
    lookup = RentLookup(db_path, config=config)
    result = lookup.lookup_compatible(
        project_name, bedrooms, sale_area_sqft,
        canonical_project_id=canonical_project_id,
        property_type=property_type, layout_type=layout_type,
        config=config,
    )
    return result["monthly_rent"], result["rent_source"]


__all__ = [
    "SCHEMA_VERSION",
    "RentScrapeError",
    "RentLookup",
    "create_rent_cache_schema",
    "build_rent_url",
    "parse_listing_card",
    "calculate_median_rent",
    "scrape_rent_by_project",
    "replace_project_rents",
    "get_project_search",
    "is_project_rent_search_fresh",
    "is_project_rent_fresh",
    "get_rent_for_sale_listing",
]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    db = "/tmp/test_rent_cache.db"
    create_rent_cache_schema(db)
    scraper = cloudscraper.create_scraper()
    listings, meta = scrape_rent_by_project(
        "Westside Three", scraper, delay=0.5, max_pages=1,
    )
    print(f"Matched {len(listings)} listings: {meta}")
    summary = calculate_median_rent(listings)
    for key, value in summary.items():
        print(f"  {key}: {value}")
