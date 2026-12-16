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
import csv
import json
import logging
import math
import sqlite3
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

import cloudscraper
import yaml
from tqdm import tqdm

import analysis_columns as analysis
import discover_districts as dd
import env_utils
import excel_export
import history as history_mod
import loan as loan_mod
import pg_common as pgb
import project_ranking
import rent_proxy as rp
import score as score_mod
import v3_pipeline

log = logging.getLogger(__name__)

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


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
                PRIMARY KEY (state, area_name, listing_type)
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
                scraped_at TEXT
            );
        """)

        for column, definition in (
            ("listing_region", "TEXT"), ("listing_district", "TEXT"),
            ("listing_meta_json", "TEXT"),
        ):
            if column not in _table_columns(conn, "sale_listings"):
                conn.execute(f"ALTER TABLE sale_listings ADD COLUMN {column} {definition}")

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
            "SELECT completed, last_page, total_pages, scraped_at FROM scrape_state "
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
    }


def upsert_scrape_state(
    db_path: str, state: str, area_name: str, listing_type: str,
    completed: bool, last_page: int, total_pages: int,
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                """INSERT OR REPLACE INTO scrape_state
                   (state, area_name, listing_type, completed, last_page,
                    total_pages, scraped_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (state, area_name, listing_type, int(completed), last_page,
                 total_pages, utc_now_iso()),
            )
    finally:
        conn.close()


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
    rows = [
        (
            item.get("listing_id"), item.get("listing_url"),
            item.get("project_name", ""), item.get("price"),
            item.get("area_sqft"), item.get("bedrooms"), item.get("bathrooms"),
            item.get("address", ""), item.get("state", ""),
            item.get("area_name", ""), item.get("district_code", ""),
            item.get("build_year"), item.get("property_type", ""),
            item.get("tenure", ""), item.get("listing_agent", ""),
            item.get("listing_region", ""), item.get("listing_district", ""),
            item.get("listing_meta_json", ""),
            when,
        )
        for item in listings
    ]
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.executemany(
                """INSERT INTO sale_listings
                   (listing_id, listing_url, project_name, price, area_sqft,
                   bedrooms, bathrooms, address, state, area_name, district_code,
                   build_year, property_type, tenure, listing_agent,
                    listing_region, listing_district, listing_meta_json, scraped_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(listing_id) DO UPDATE SET
                    listing_url=excluded.listing_url,
                    project_name=excluded.project_name,
                    price=excluded.price,
                    area_sqft=excluded.area_sqft,
                    bedrooms=excluded.bedrooms,
                    bathrooms=excluded.bathrooms,
                    address=excluded.address,
                    state=excluded.state,
                    area_name=excluded.area_name,
                    district_code=excluded.district_code,
                    build_year=excluded.build_year,
                    property_type=excluded.property_type,
                    tenure=excluded.tenure,
                    listing_agent=excluded.listing_agent,
                    listing_region=excluded.listing_region,
                    listing_district=excluded.listing_district,
                    listing_meta_json=excluded.listing_meta_json,
                    scraped_at=excluded.scraped_at""",
                rows,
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
) -> str:
    """Sale URL. Uses district code when available, otherwise a real keyword."""
    return pgb.build_search_url(
        "sale", page,
        district_code=district_code,
        freetext=None if district_code else area_name,
        config=config,
    )


def parse_sale_listing(
    entry: dict, area_name: str, state: str,
    district_code: str | None, config: Mapping[str, Any] | None = None,
) -> dict | None:
    """Parse one sale listing from the current PropertyGuru card schema."""
    try:
        listing_data = entry.get("listingData", {}) or {}
        listing_id = listing_data.get("id")
        if not listing_id:
            return None

        type_code = pgb.listing_type_code(entry)
        if type_code and str(type_code).upper() not in {"SALE", "NEW"}:
            return None

        price = pgb.parse_price(entry)
        cfg = (config or {}).get("scraper", {})
        min_price = float(cfg.get("min_price", 100_000))
        max_price = float(cfg.get("max_price", 1_000_000))
        if not (max(MIN_SALE_PRICE, min_price) <= price <= min(max_price, MAX_SALE_PRICE)):
            return None

        features = pgb.parse_listing_features(listing_data.get("listingFeatures"))
        area_sqft = _num(listing_data.get("floorArea"))
        if area_sqft is None:
            area_sqft = features.get("area_sqft")
        if not area_sqft or not (MIN_SALE_AREA_SQFT <= area_sqft <= MAX_SALE_AREA_SQFT):
            return None

        bedrooms = _int(listing_data.get("bedrooms"))
        if bedrooms is None:
            bedrooms = features.get("bedrooms")
        bathrooms = _int(listing_data.get("bathrooms"))
        if bathrooms is None:
            bathrooms = features.get("bathrooms")
        if bedrooms is not None and bedrooms < 0:
            bedrooms = None

        standard = listing_data.get("additionalData", {}) or {}
        region = str(standard.get("regionText") or "").strip()
        if region and pgb.normalize_state(region) not in ALLOWED_REGIONS:
            log.debug("Skipping out-of-scope listing %s in %s", listing_id, region)
            return None

        property_type = (
            features.get("property_type")
            or (listing_data.get("property", {}) or {}).get("subTypeText")
            or ""
        )
        if property_type and property_type.lower() not in pgb.ALLOWED_PROPERTY_TYPES:
            return None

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
        listing_meta = {
            "listing_title": str(listing_data.get("localizedTitle") or "").strip(),
            "badges": listing_data.get("badges") or [],
            "features": listing_data.get("listingFeatures") or [],
            "price_pretty": listing_data.get("pricePretty"),
            "price_type": (standard.get("priceType") or ""),
            "agent": agent_info,
            "agent_agency": agent_info.get("agencyName") if isinstance(agent_info, dict) else "",
            "agent_license": agent_info.get("license") if isinstance(agent_info, dict) else "",
            "agent_verified": agent_info.get("isVerified") if isinstance(agent_info, dict) else None,
        }

        return {
            "listing_id": listing_id,
            "listing_url": listing_data.get("url", "") or "",
            "project_name": str(listing_data.get("localizedTitle") or "").strip(),
            "price": float(price),
            "area_sqft": float(area_sqft),
            "bedrooms": bedrooms,
            "bathrooms": bathrooms,
            "address": listing_data.get("fullAddress", "") or "",
            "state": state,
            "area_name": area_name,
            "district_code": district_code or "",
            "build_year": int(build_year) if build_year else None,
            "property_type": property_type,
            "tenure": tenure,
            "listing_agent": agent_name,
            "listing_region": region,
            "listing_district": (standard.get("districtText") or ""),
            "listing_meta_json": json.dumps(
                listing_meta, ensure_ascii=False, separators=(",", ":"),
            ),
        }
    except Exception as exc:
        log.warning("Failed to parse sale listing: %s", exc)
        return None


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
    except Exception as exc:
        result["reason"] = f"request failed: {exc}"
        return result
    result["final_url"] = getattr(response, "url", "")
    if getattr(response, "status_code", None) != 200:
        result["status"] = "inactive"
        result["reason"] = f"HTTP {getattr(response, 'status_code', '?')}"
        return result
    try:
        page_data, _ = pgb.extract_page_payload(response.text)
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

        except Exception as exc:
            log.warning("Exception on attempt %s: %s", attempt, exc)
            time.sleep(delay * attempt)

    log.error("Failed to scrape page after %s retries", max_retries)
    return None


def scrape_sale_area(
    state: str, area_name: str, district_code: str | None,
    config: dict, scraper: cloudscraper.CloudScraper,
    db_path: str, resume: bool = True,
) -> int:
    """Scrape all sale pages for one area. Returns parsed listing count."""
    cfg = config.get("scraper", {})
    delay = float(cfg.get("request_delay_seconds", 2))
    max_keyword_pages = int(cfg.get("max_keyword_pages", 5))
    started_at = utc_now_iso()

    state_info = get_scrape_state(db_path, state, area_name)
    last_page = 0
    total_pages = 0
    if resume and state_info and not state_info["completed"]:
        last_page = state_info["last_page"]
        total_pages = state_info["total_pages"]
        log.info("Resuming %s [%s] from page %s/%s", area_name, state, last_page + 1, total_pages)

    page = last_page + 1
    max_pages = max_keyword_pages if not district_code else 999
    if total_pages > 0:
        max_pages = min(max_pages, total_pages)
    listings_count = 0
    using_keyword = not district_code

    log.info("→ %s [%s] %s", area_name, state, district_code or "(keyword)")

    while True:
        url = build_sale_url(None if using_keyword else district_code, area_name, page, config)
        result = scrape_sale_page(url, scraper, delay, int(cfg.get("max_retries", 3)))
        if result is None:
            log.error("Failed to scrape %s page %s; leaving area incomplete", area_name, page)
            break

        listings_raw, new_total, current_page, result_count = result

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
            continue

        total_pages = new_total if new_total > 0 else total_pages
        if total_pages > 0:
            max_pages = min(max_pages, total_pages)

        if total_pages == 0 and not listings_raw:
            log.info("No listings found for %s", area_name)
            upsert_scrape_state(db_path, state, area_name, "sale", True, page, 0)
            if not resume:
                purged = purge_stale_area_listings(db_path, state, area_name, started_at)
                if purged:
                    log.info("  purged %s stale listings for %s", purged, area_name)
            break

        parsed = []
        for entry in listings_raw:
            item = parse_sale_listing(entry, area_name, state, district_code, config)
            if item:
                parsed.append(item)
        upsert_sale_listings(db_path, parsed)
        listings_count += len(parsed)
        upsert_scrape_state(db_path, state, area_name, "sale", False, page, total_pages)

        if page >= max_pages:
            label = f" [{district_code}]" if district_code else ""
            log.info(
                "Completed %s [%s]: %s parsed on %s/%s pages%s",
                area_name, state, listings_count, page, total_pages, label,
            )
            upsert_scrape_state(db_path, state, area_name, "sale", True, page, total_pages)
            if not resume:
                purged = purge_stale_area_listings(db_path, state, area_name, started_at)
                if purged:
                    log.info("  purged %s stale listings for %s", purged, area_name)
            break

        page += 1

    return listings_count


# ── Rent scraping ───────────────────────────────────────────────────────────

def collect_unique_projects(db_path: str) -> list[dict]:
    """Unique sale project names, excluding marketing-copy 'titles'."""
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT project_name, COUNT(*) AS n FROM sale_listings "
            "WHERE TRIM(project_name) != '' GROUP BY project_name ORDER BY n DESC"
        ).fetchall()
    finally:
        conn.close()
    projects = []
    skipped = 0
    for project_name, _ in rows:
        if pgb.is_marketing_title(project_name):
            skipped += 1
            continue
        projects.append({"project_name": project_name})
    if skipped:
        log.info("Skipped %s marketing-title project names during rent search", skipped)
    return projects


def scrape_rent_for_projects(
    projects: list[dict], config: dict, scraper: cloudscraper.CloudScraper,
    refresh: bool = False,
) -> dict:
    """Refresh stale-project rents via direct keyword search."""
    db_path = str(RENT_CACHE_DB)
    rp.create_rent_cache_schema(db_path)
    cfg = config.get("scraper", {})
    ttl = int(cfg.get("rent_cache_ttl_days", 31))
    max_pages = int(cfg.get("max_rent_pages", 2))
    delay = float(cfg.get("rent_request_delay_seconds", 0.5))
    searched = refreshed = skipped = failed = 0

    rent_pbar = tqdm(projects, desc="Phase C", unit="proj", leave=True,
                     bar_format="{desc}: {n_fmt}/{total_fmt} [{elapsed}<{remaining}]")
    for proj in rent_pbar:
        project_name = proj["project_name"]
        rent_pbar.set_postfix_str(project_name[:35], refresh=False)
        if not refresh and rp.is_project_rent_fresh(db_path, project_name, ttl):
            skipped += 1
            continue

        searched += 1
        try:
            listings, meta = rp.scrape_rent_by_project(
                project_name, scraper, delay=delay, max_pages=max_pages, config=config,
            )
            rp.replace_project_rents(
                db_path, project_name, listings, searched_at=utc_now_iso(), meta=meta,
            )
            refreshed += 1
            if listings:
                log.debug("  rent %s: %s listings", project_name, len(listings))
        except Exception as exc:
            failed += 1
            log.warning("Rent refresh failed for %s (old cache preserved): %s", project_name, exc)

    rent_pbar.close()
    result = {
        "projects": len(projects), "searched": searched,
        "refreshed": refreshed, "skipped_fresh": skipped, "failed": failed,
    }
    log.info("Rent refresh summary: %s", result)
    return result


# ── Metrics and scoring ─────────────────────────────────────────────────────

def deduplicate_listings(listings: list[dict]) -> list[dict]:
    """Deduplicate by listing id, URL, then unit fingerprint."""
    seen_ids: set[Any] = set()
    seen_urls: set[str] = set()
    seen_fingerprints: set[tuple] = set()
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

        price = item.get("price")
        area = item.get("area_sqft")
        if item.get("project_name") and price and area:
            fingerprint = (
                item["project_name"], round(float(price), 2),
                item.get("bedrooms"), round(float(area)),
            )
            if fingerprint in seen_fingerprints:
                continue
            seen_fingerprints.add(fingerprint)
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
        "canonical_project_id": "",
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
    }
    row.update(_listing_meta_fields(item))
    return row


def calculate_all_metrics(
    state_db: str, config: dict,
) -> tuple[list[dict], list[dict]]:
    """Join clean rents, compute current-market financials and scores.

    Returns (scored_results, unscored_rows).
    """
    loan_cfg = config.get("loan", {})
    costs_cfg = config.get("costs", {})
    rent_cfg = config.get("rent", {})
    acquisition_cfg = config.get("acquisition", {})
    scoring_cfg = config.get("scoring", {})
    weights = scoring_cfg.get("weights", {})
    thresholds = scoring_cfg.get("thresholds", {})
    mrt_scores = scoring_cfg.get("mrt_manual_scores", {})
    shortlist_cfg = config.get("shortlist", {})
    min_shortlist_confidence = str(shortlist_cfg.get("min_rent_confidence", "medium"))
    max_shortlist_gross_yield = float(shortlist_cfg.get("max_gross_yield_pct", 15.0))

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
    rent_lookup = rp.RentLookup(
        str(RENT_CACHE_DB),
        min_psf_comparables=int(rent_cfg.get("min_psf_comparables", 3)),
        max_psf_fallback_bedrooms=int(rent_cfg.get("psf_fallback_max_bedrooms", 3)),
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
        valid_sale.append(item)

    # Comparable price/supply groups. Exclude the subject listing when
    # calculating each comparison; the old version included the listing itself.
    project_all: dict[str, list[tuple[Any, float]]] = {}
    project_bed: dict[tuple[str, int], list[tuple[Any, float]]] = {}
    project_counts: dict[str, int] = {}
    for item in valid_sale:
        project = item["project_name"]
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
        project = item["project_name"]
        bedrooms = _bedroom_count(item.get("bedrooms"))
        area_sqft = float(item["area_sqft"])
        price = float(item["price"])
        psf = round(price / area_sqft, 2)
        listing_id = item["listing_id"]

        rent = rent_lookup.lookup(project, bedrooms, area_sqft)
        if not rent.get("monthly_rent"):
            unscored.append(_base_unscored(item, "no comparable project rent"))
            continue

        rent_asking = float(rent["monthly_rent"])
        monthly_rent = round(rent_asking * (1.0 - haircut / 100.0), 2)
        if monthly_rent <= 0:
            unscored.append(_base_unscored(item, "rent estimate after haircut is zero"))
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
            "project_name": project,
            "address": item.get("address", ""),
            "state": item.get("state", ""),
            "area_name": item.get("area_name", ""),
            "listing_region": item.get("listing_region", ""),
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
            "rent_sample_count": rent["rent_sample_count"],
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
            "down_payment": cash["down_payment"],
            "loan_amount": cash["loan_amount"],
            "monthly_loan": cash["monthly_loan_repayment"],
            "monthly_operating_costs": cash["monthly_operating_costs"],
            "total_monthly_costs": cash["total_monthly_costs"],
            "net_monthly_cash_flow": cash["net_monthly_cash_flow"],
            "monthly_noi": cash["monthly_noi"],
            "annual_rent": cash["annual_rent"],
            "annual_noi": cash["annual_noi"],
            "gross_yield_pct": cash["gross_yield_pct"],
            "net_yield_pct": cash["net_yield_pct"],
            "cash_on_cash_return_pct": cash["cash_on_cash_return_pct"],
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
        }
        result.update(_listing_meta_fields(item))
        result.update({
            "canonical_project_id": "",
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
            "price_original": price,
            "price_corrected_by_ai": "no",
        })
        analysis.add_analysis_columns(result, config)
        results.append(result)

    for row in unscored:
        analysis.add_analysis_columns(
            row, config, missing_reason=row.get("unscored_reason", "insufficient data"),
        )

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
]


def write_csv(results: list[dict], output_path: Path, fieldnames: list[str]) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(results)
    log.info("Wrote %s rows to %s", len(results), output_path)


def write_rent_listings_csv(db_path: str, output_path: Path) -> int:
    if not Path(db_path).exists():
        log.warning("Rent cache DB not found: %s", db_path)
        return 0
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(row) for row in conn.execute(
            "SELECT project_name, listing_id, rent, bedrooms, bathrooms, area_sqft, "
            "address, district, region, url, source_query, scraped_at "
            "FROM rent_project_listings ORDER BY project_name, bedrooms, rent"
        ).fetchall()]
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    fieldnames = [
        "project_name", "listing_id", "rent", "bedrooms", "bathrooms", "area_sqft",
        "address", "district", "region", "url", "source_query", "scraped_at",
    ]
    write_csv(rows, output_path, fieldnames)
    return len(rows)


def write_area_progress_csv(
    state_db: str, rent_cache_db: str, cities_path: str,
    district_map: Mapping[str, str] | None = None,
) -> None:
    """Write state-qualified area progress, codes and listing counts."""
    with open(cities_path, encoding="utf-8") as handle:
        cities = json.load(handle)

    conn = sqlite3.connect(state_db)
    scrape_state: dict[tuple[str, str], dict] = {}
    try:
        for row in conn.execute(
            "SELECT state, area_name, completed, last_page, total_pages, scraped_at "
            "FROM scrape_state WHERE listing_type = 'sale'"
        ):
            scrape_state[(row[0], row[1])] = {
                "completed": bool(row[2]), "last_page": row[3],
                "total_pages": row[4], "scraped_at": row[5] or "",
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
            })

    fieldnames = [
        "area_name", "state", "district_code", "qualified_sale_listings",
        "completed", "last_page", "total_pages", "scraped_at",
    ]
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with open(AREA_PROGRESS_CSV, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    log.info("Wrote %s areas to %s", len(rows), AREA_PROGRESS_CSV)
    log.info("  Total sale listings: %s", sum(sale_counts.values()))
    log.info("  Total clean rent listings: %s across %s projects", rent_count, rent_projects)


def write_run_metadata(
    config: dict, scored: list[dict], unscored: list[dict],
    shortlist: list[dict] | None = None,
    v3_result: dict | None = None,
) -> None:
    def _range(values: list[str]) -> dict:
        clean = sorted(value for value in values if value)
        return {"min": clean[0] if clean else "", "max": clean[-1] if clean else ""}

    sale_range = _range([str(row.get("sale_scraped_at") or "") for row in scored])
    rent_range = _range([str(row.get("rent_scraped_at") or "") for row in scored])
    with open(CITIES_FILE, encoding="utf-8") as handle:
        cities = json.load(handle)
    defined_areas = sum(len(areas) for areas in cities.values())
    conn = sqlite3.connect(str(STATE_DB))
    try:
        areas_with_sale_data = conn.execute(
            "SELECT COUNT(*) FROM (SELECT DISTINCT state, area_name FROM sale_listings)"
        ).fetchone()[0]
        sale_rows = conn.execute("SELECT COUNT(*) FROM sale_listings").fetchone()[0]
    finally:
        conn.close()
    rent_conn = sqlite3.connect(str(RENT_CACHE_DB))
    try:
        rent_rows = rent_conn.execute(
            "SELECT COUNT(*) FROM rent_project_listings"
        ).fetchone()[0]
        rent_projects_with_data = rent_conn.execute(
            "SELECT COUNT(*) FROM rent_project_stats WHERE listing_count > 0"
        ).fetchone()[0]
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
            "history_database": str(PROJECT_ROOT / config.get("history", {}).get(
                "database", "market_history.db",
            )),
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
        },
    }
    if (metadata["sale_data_age_days"] or 0) > 30:
        metadata["warnings"].append(
            "Sale listing snapshot is older than 30 days; run a full scrape before acting."
        )
    if (metadata["rent_data_age_days"] or 0) > 31:
        metadata["warnings"].append(
            "Rent cache is older than its TTL; refresh with --refresh-rent."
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
            "No project met the current five-sale-unit/five-rental evidence threshold."
        )
    elif v3_result:
        metadata["warnings"].append(
            "Project ranking is provisional: historical consistency needs at least "
            "3 independent completed monthly snapshots (6+ for stronger confidence)."
        )
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with open(RUN_METADATA_JSON, "w", encoding="utf-8") as handle:
        json.dump(metadata, handle, indent=2, default=str)
    for warning in metadata["warnings"]:
        log.warning(warning)
    log.info("Wrote run metadata to %s", RUN_METADATA_JSON)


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


# ── Main pipeline ───────────────────────────────────────────────────────────

def run_scraper(
    resume: bool = False, dry_run: bool = False,
    max_areas: int | None = None, proxy_url: str | None = None,
    target_area: str | None = None, skip_sale: bool = False,
    rescore_only: bool = False, refresh_rent: bool = False,
    verify_shortlist: bool = False,
) -> None:
    config = load_config()
    scraper: cloudscraper.CloudScraper | None = None
    district_map: dict[str, str] = {}
    city_codes: dict[str, str] = {}

    if not rescore_only or verify_shortlist:
        scraper = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "darwin", "desktop": True},
        )
        if proxy_url:
            log.info("Using proxy: %s", proxy_url)
            scraper.proxies = {"http": proxy_url, "https": proxy_url}

    if not skip_sale and not rescore_only:
        log.info("Phase A: discovering live district codes...")
        discovered = dd.discover_all_districts(
            str(CITIES_FILE), scraper,
            delay=float(config.get("scraper", {}).get("request_delay_seconds", 2)),
            pages_to_scrape=20,
        )
        for key, info in discovered.items():
            if isinstance(info, dict):
                district_map[key] = info.get("code") or ""
                if info.get("code"):
                    city_codes[key] = info["code"]

        if dry_run:
            with_code = sum(1 for code in district_map.values() if code)
            print(f"\nDry run: {len(discovered)} state-qualified areas, "
                  f"{with_code} with district codes")
            for key, info in sorted(discovered.items()):
                print(f"  {key} → code={info.get('code') or 'keyword'}")
            return

        log.info("Phase B: scraping sale listings...")
        create_state_schema(str(STATE_DB))
        cities = load_cities()
        candidates = [
            (state, area) for state, areas in cities.items() for area in areas
            if not target_area or target_area.lower() in area.lower()
        ]
        if resume:
            candidates = [
                pair for pair in candidates
                if not (
                    (state_info := get_scrape_state(str(STATE_DB), pair[0], pair[1]))
                    and state_info["completed"]
                )
            ]
        if max_areas:
            candidates = candidates[:max_areas]

        progress = tqdm(candidates, desc="Phase B", unit="area", leave=True,
                        bar_format="{desc}: {n_fmt}/{total_fmt} [{elapsed}<{remaining}]")
        for state, area_name in progress:
            progress.set_postfix_str(area_name[:30], refresh=False)
            code = district_map.get(pgb.area_key(state, area_name)) or None
            count = scrape_sale_area(
                state, area_name, code, config, scraper,
                str(STATE_DB), resume=resume,
            )
            log.info("  %s [%s]: %s listings parsed", area_name, state, count)
        progress.close()
    elif not rescore_only:
        log.info("Skipping sale scrape; using existing sale_listings data.")
        if not Path(STATE_DB).exists() or not Path(RENT_CACHE_DB).exists():
            log.warning("State/rent DB missing; run a full scrape first.")

    create_state_schema(str(STATE_DB))
    rp.create_rent_cache_schema(str(RENT_CACHE_DB))

    if not rescore_only:
        log.info("Phase C: refreshing rents for stale projects...")
        projects = collect_unique_projects(str(STATE_DB))
        scrape_rent_for_projects(projects, config, scraper, refresh=refresh_rent)

    log.info("Phase D/E: scoring, ranking and writing outputs...")
    scored, unscored = calculate_all_metrics(str(STATE_DB), config)
    history_db = str(PROJECT_ROOT / config.get("history", {}).get(
        "database", "market_history.db",
    ))
    run_started_at = utc_now_iso()
    v3_result = v3_pipeline.process_v3(
        scored, unscored, config,
        state_db=str(STATE_DB), rent_db=str(RENT_CACHE_DB),
        history_db=history_db, scraper=scraper,
        verify_shortlist=verify_shortlist, rescore_only=rescore_only,
        run_id=history_mod.new_run_id(),
        snapshot_date=history_mod.snapshot_date_today(),
        started_at=run_started_at,
        mode="rescore" if rescore_only else "full",
    )
    shortlist = v3_result["shortlist"]
    scored.sort(key=lambda row: (
        float(row.get("_adjusted_score_raw") or 0.0),
        float(row.get("_revised_investment_score_raw") or 0.0),
        1 if row.get("default_shortlist_eligible") == "yes" else 0,
    ), reverse=True)
    unscored.sort(key=lambda row: (row.get("state") or "", row.get("area_name") or "",
                                  row.get("project_name") or ""))

    write_csv(scored, ALL_SALES_CSV, SCORED_FIELDS)
    write_csv(unscored, UNSCORED_SALES_CSV, UNSCORED_FIELDS)
    write_csv(shortlist, SHORTLIST_CSV, SCORED_FIELDS)
    write_csv(v3_result["project_rows"], BEST_PROJECTS_CSV, project_ranking.PROJECT_COLUMNS)
    write_csv(
        v3_result["suspicious_rows"], SUSPICIOUS_CSV,
        v3_pipeline.SUSPICIOUS_FIELDS,
    )
    write_csv(
        v3_result["project_history_rows"], PROJECT_HISTORY_CSV,
        ["Snapshot Month"] + project_ranking.PROJECT_COLUMNS,
    )
    audit_fields = list(v3_result["verification_audit_rows"][0].keys()) if v3_result["verification_audit_rows"] else []
    write_csv(v3_result["verification_audit_rows"], VERIFICATION_AUDIT_CSV, audit_fields)
    project_rank_rows = [
        {**row, "Rank": row.get("Rank") if isinstance(row.get("Rank"), int) else "—"}
        for row in v3_result["project_rows"]
    ]
    wrote_workbook = excel_export.export_workbook(
        WORKBOOK_PATH,
        [
            ("Best Projects", project_rank_rows, project_ranking.PROJECT_COLUMNS),
            ("Top Shortlist", shortlist, SCORED_FIELDS),
            ("Suspicious Listings", v3_result["suspicious_rows"], v3_pipeline.SUSPICIOUS_FIELDS),
            ("Project History", v3_result["project_history_rows"],
             ["Snapshot Month"] + project_ranking.PROJECT_COLUMNS),
            ("Verification Audit", v3_result["verification_audit_rows"], audit_fields),
        ],
        notes=[
            "Asking prices and rents are not achieved transaction/tenancy data.",
            "A live listing page is not proof that the unit is genuinely available at that price.",
            "Project ranking is provisional until at least 3 independent monthly completed snapshots exist.",
            "Review suspicious_listings.csv and verification_audit.csv before contacting agents.",
        ],
    )
    if wrote_workbook:
        log.info("Wrote Excel workbook to %s", WORKBOOK_PATH)
    else:
        log.warning("openpyxl unavailable; skipped workbook export (CSV outputs are complete).")
    write_rent_listings_csv(str(RENT_CACHE_DB), ALL_RENTALS_CSV)

    # On rescore-only runs, recover codes already stored on sale listings.
    if not city_codes:
        conn = sqlite3.connect(str(STATE_DB))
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
        str(STATE_DB), str(RENT_CACHE_DB), str(CITIES_FILE), city_codes,
    )
    write_run_metadata(config, scored, unscored, shortlist, v3_result)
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
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="Verbose debug logging")
    args = parser.parse_args()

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
        )
    except KeyboardInterrupt:
        log.info("Interrupted by user")
        sys.exit(1)
    except Exception as exc:
        log.exception("Fatal error: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
