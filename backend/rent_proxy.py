#!/usr/bin/env python3
"""Rent scraping and rent-cache lookup.

What changed from the first version
-----------------------------------
* Rent is searched with ``freetext=<project>``, not by re-scraping entire
  districts or with ``_freetextDisplay``. Only a small number of pages are
  needed, and the project is searched directly.
* Project matching is deliberately conservative. Two shared words no longer
  merge unrelated buildings (which previously attached the same rental to
  several projects and produced RM 200,000 "monthly rents").
* Prices are read from ``listingData.price.value``. The old code relied on
  ``gaProduct.price`` and could pick up a sale price from a promoted card.
* A listing must have a plausible monthly rent and rent-per-sqft. Outliers
  are removed within each bedroom group.
* The old project-wide median fallback for a missing bedroom count is gone.
  When there is no same-bedroom comp we either use a rent-psf × sale-area
  estimate (low confidence) or return no estimate. Averaging 1BR and 3BR rents
  was a material source of error.
* Rent data is timestamped and has a TTL, so monthly runs actually refresh it.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import cloudscraper

import pg_common as pgb

log = logging.getLogger(__name__)

SCHEMA_VERSION = 2
MIN_MONTHLY_RENT = 300.0
MAX_MONTHLY_RENT = 50_000.0
MIN_AREA_SQFT = 100.0
MAX_AREA_SQFT = 10_000.0
MIN_RENT_PSF = 0.20
MAX_RENT_PSF = 50.0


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


# ---------------------------------------------------------------------------
# Schema and migration
# ---------------------------------------------------------------------------

def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}


def _backup_legacy_db(db_path: str, stamp: str) -> str:
    src = Path(db_path)
    backup = src.with_name(f"{src.stem}.v1-backup-{stamp}{src.suffix}")
    shutil.copy2(src, backup)
    return str(backup)


def create_rent_cache_schema(db_path: str) -> None:
    """Create the v2 rent tables.

    v1 caches contained unvalidated, cross-project rents. They are backed up
    (never silently discarded) and replaced with an empty v2 schema. The next
    Phase C run repopulates them using direct project searches.
    """
    conn = sqlite3.connect(db_path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = _existing_tables(conn)
        if version < SCHEMA_VERSION and tables:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = _backup_legacy_db(db_path, stamp)
            log.warning(
                "Old rent cache schema (v%s) backed up to %s and reset; "
                "rent data will be refreshed by Phase C.",
                version, backup,
            )
            for table in (
                "rent_cache", "rent_project_listings", "rent_project_stats",
                "rent_project_searches",
            ):
                conn.execute(f"DROP TABLE IF EXISTS {table}")

        conn.executescript("""
            CREATE TABLE IF NOT EXISTS rent_project_listings (
                listing_id INTEGER PRIMARY KEY,
                project_name TEXT NOT NULL,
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
                scraped_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_rent_listing_project
                ON rent_project_listings (project_name);

            CREATE TABLE IF NOT EXISTS rent_cache (
                project_name TEXT NOT NULL,
                bedrooms INTEGER NOT NULL,
                median_rent REAL NOT NULL,
                listing_count INTEGER NOT NULL,
                median_rent_psf REAL,
                scraped_at TEXT,
                PRIMARY KEY (project_name, bedrooms)
            );

            CREATE TABLE IF NOT EXISTS rent_project_stats (
                project_name TEXT PRIMARY KEY,
                listing_count INTEGER NOT NULL,
                median_rent REAL,
                median_rent_psf REAL,
                scraped_at TEXT
            );

            CREATE TABLE IF NOT EXISTS rent_project_searches (
                project_name TEXT PRIMARY KEY,
                searched_at TEXT NOT NULL,
                status TEXT NOT NULL,
                page_count INTEGER NOT NULL DEFAULT 0,
                result_count INTEGER NOT NULL DEFAULT 0,
                matched_count INTEGER NOT NULL DEFAULT 0,
                message TEXT
            );
        """)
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
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def build_rent_url(project_name: str, page: int = 1, config: Mapping[str, Any] | None = None) -> str:
    """Build a project-keyword rent search URL.

    The old signature took a district code and scraped every rental page in
    the district for each project. That was both slow and vulnerable to
    unrelated-project contamination.
    """
    if not project_name.strip():
        raise ValueError("project_name is required")
    return pgb.build_search_url("rent", page, freetext=project_name, config=config)


def parse_listing_card(listing_entry: dict, *, source_query: str = "") -> dict | None:
    """Extract a validated rent listing from one ``listingsData`` entry."""
    try:
        listing_data = listing_entry.get("listingData", {}) or {}
        listing_id = listing_data.get("id")
        if not listing_id:
            return None

        type_code = pgb.listing_type_code(listing_entry)
        if type_code and str(type_code).upper() != "RENT":
            return None

        rent = pgb.parse_price(listing_entry)
        if not (MIN_MONTHLY_RENT <= rent <= MAX_MONTHLY_RENT):
            return None

        features = pgb.parse_listing_features(listing_data.get("listingFeatures"))
        bedrooms = listing_data.get("bedrooms")
        if bedrooms is None:
            bedrooms = features.get("bedrooms")
        bathrooms = listing_data.get("bathrooms")
        if bathrooms is None:
            bathrooms = features.get("bathrooms")
        area_sqft = _to_float(listing_data.get("floorArea"))
        if area_sqft is None:
            area_sqft = features.get("area_sqft")

        bedrooms = _to_int(bedrooms)
        bathrooms = _to_int(bathrooms)
        if bedrooms is not None and not (0 <= bedrooms <= 12):
            return None
        if area_sqft is not None and not (MIN_AREA_SQFT <= area_sqft <= MAX_AREA_SQFT):
            area_sqft = None
        if area_sqft and area_sqft > 0:
            rent_psf = rent / area_sqft
            if not (MIN_RENT_PSF <= rent_psf <= MAX_RENT_PSF):
                return None

        additional = listing_data.get("additionalData", {}) or {}
        project_title = str(listing_data.get("localizedTitle") or "").strip()
        address = listing_data.get("fullAddress", "") or ""
        url = listing_data.get("url", "") or ""
        property_data = listing_data.get("property", {}) or {}

        return {
            "id": listing_id,
            "rent": float(rent),
            "bedrooms": bedrooms,
            "bathrooms": bathrooms,
            "area_sqft": area_sqft,
            "project_title": project_title,
            "property_type": (
                features.get("property_type")
                or property_data.get("subTypeText")
                or ""
            ),
            "address": address,
            "district": additional.get("districtText", "") or "",
            "region": additional.get("regionText", "") or "",
            "url": url,
            "source_query": source_query,
        }
    except Exception as exc:  # parsing failure must not kill the whole page
        log.warning("Failed to parse rent listing: %s", exc)
        return None


def _filter_rent_outliers(listings: list[dict]) -> list[dict]:
    """Remove extreme rents within each bedroom group for one project."""
    groups: dict[int | None, list[dict]] = {}
    for listing in listings:
        groups.setdefault(listing.get("bedrooms"), []).append(listing)

    kept: list[dict] = []
    for _, group in groups.items():
        if len(group) < 3:
            kept.extend(group)
            continue
        rents = [float(item["rent"]) for item in group]
        median_rent = statistics.median(rents)
        if median_rent <= 0:
            continue
        for item in group:
            rent = float(item["rent"])
            # Tight enough to remove promoted sale prices / agent typos, loose
            # enough to retain unusually cheap or upgraded units.
            if 0.30 * median_rent <= rent <= 3.0 * median_rent:
                kept.append(item)
    return kept


def calculate_median_rent(project_listings: list[dict]) -> dict:
    """Calculate per-bedroom and project-level medians for clean listings."""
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
) -> tuple[list[dict], dict]:
    """Search rent listings directly by project keyword.

    Returns ``(matched_listings, metadata)``. Raises RentScrapeError on a page
    error so the caller can preserve the previous cache instead of replacing
    it with an empty result.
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
            parsed = parse_listing_card(entry, source_query=project_name)
            if not parsed or parsed["id"] in seen_ids:
                continue
            if not pgb.project_matches(parsed.get("project_title", ""), project_name):
                continue
            seen_ids.add(parsed["id"])
            matched.append(parsed)

        pagination = page_data.get("data", {}).get("paginationData", {}) or {}
        total_pages = _to_int(pagination.get("totalPages")) or 1
        if not raw_listings or page >= total_pages:
            break
        page += 1

    matched = _filter_rent_outliers(matched)
    meta = {
        "page_count": page_count,
        "result_count": result_count,
        "matched_count": len(matched),
        "status": "ok",
        "message": "",
    }
    return matched, meta


def replace_project_rents(
    db_path: str,
    project_name: str,
    listings: list[dict],
    *,
    searched_at: str | None = None,
    meta: Mapping[str, Any] | None = None,
) -> dict:
    """Replace all cached rent records for one project atomically."""
    searched_at = searched_at or utc_now()
    meta = dict(meta or {})
    listings = _filter_rent_outliers(listings)
    summary = calculate_median_rent(listings)

    for listing in listings:
        listing["project_name"] = project_name

    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("DELETE FROM rent_project_listings WHERE project_name = ?", (project_name,))
            conn.execute("DELETE FROM rent_cache WHERE project_name = ?", (project_name,))
            conn.execute("DELETE FROM rent_project_stats WHERE project_name = ?", (project_name,))

            conn.executemany(
                """INSERT OR REPLACE INTO rent_project_listings
                   (listing_id, project_name, project_title, rent, bedrooms,
                    bathrooms, area_sqft, address, district, region, url,
                    source_query, scraped_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        item.get("id"), project_name, item.get("project_title", ""),
                        item.get("rent"), item.get("bedrooms"), item.get("bathrooms"),
                        item.get("area_sqft"), item.get("address", ""),
                        item.get("district", ""), item.get("region", ""),
                        item.get("url", ""), item.get("source_query", project_name),
                        searched_at,
                    )
                    for item in listings
                ],
            )

            for key, value in summary.items():
                if key in {"project_median", "project_median_rent_psf", "project_count"}:
                    continue
                conn.execute(
                    """INSERT OR REPLACE INTO rent_cache
                       (project_name, bedrooms, median_rent, listing_count,
                        median_rent_psf, scraped_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        project_name, int(key), value["median_rent"],
                        value["count"], value.get("median_rent_psf"), searched_at,
                    ),
                )

            conn.execute(
                """INSERT OR REPLACE INTO rent_project_stats
                   (project_name, listing_count, median_rent, median_rent_psf, scraped_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    project_name, len(listings), summary.get("project_median"),
                    summary.get("project_median_rent_psf"), searched_at,
                ),
            )
            conn.execute(
                """INSERT OR REPLACE INTO rent_project_searches
                   (project_name, searched_at, status, page_count, result_count,
                    matched_count, message)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    project_name, searched_at, str(meta.get("status", "ok")),
                    int(meta.get("page_count", 0)), int(meta.get("result_count", 0)),
                    len(listings), str(meta.get("message", "")),
                ),
            )
    finally:
        conn.close()
    return summary


def get_project_search(db_path: str, project_name: str) -> dict | None:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM rent_project_searches WHERE project_name = ?",
            (project_name,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def is_project_rent_fresh(
    db_path: str,
    project_name: str,
    ttl_days: int = 31,
    *,
    now: datetime | None = None,
) -> bool:
    """True when this project was successfully searched within the TTL.

    A zero-match result counts as fresh too; otherwise every run would hammer
    projects that genuinely have no rental listings.
    """
    search = get_project_search(db_path, project_name)
    if not search or search.get("status") != "ok":
        return False
    searched_at = _parse_iso(search.get("searched_at"))
    if not searched_at:
        return False
    now = now or datetime.now(timezone.utc)
    return now - searched_at <= timedelta(days=ttl_days)


# ---------------------------------------------------------------------------
# Lookup used by scoring
# ---------------------------------------------------------------------------

class RentLookup:
    """Preloaded, indexed lookup of rent estimates for scoring."""

    def __init__(
        self,
        db_path: str,
        min_psf_comparables: int = 3,
        max_psf_fallback_bedrooms: int = 3,
    ):
        self.min_psf_comparables = int(min_psf_comparables)
        self.max_psf_fallback_bedrooms = int(max_psf_fallback_bedrooms)
        self.exact: dict[tuple[str, int], dict] = {}
        self.stats: dict[str, dict] = {}

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            for row in conn.execute(
                "SELECT project_name, bedrooms, median_rent, listing_count, "
                "median_rent_psf, scraped_at FROM rent_cache WHERE bedrooms >= 0"
            ):
                self.exact[(row["project_name"], row["bedrooms"])] = dict(row)
            for row in conn.execute(
                "SELECT project_name, listing_count, median_rent, median_rent_psf, "
                "scraped_at FROM rent_project_stats"
            ):
                self.stats[row["project_name"]] = dict(row)
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

    def lookup(self, project_name: str, bedrooms: int | None, area_sqft: float | None) -> dict:
        """Return a rental estimate with confidence metadata.

        Lookup order:
        1. Same project + same bedroom median.
        2. Same project rent-psf median × this unit's size (if enough rent
           records have a usable area).
        3. For unknown bedroom counts only: project-wide median.

        The old fallback to project-wide median for known bedroom counts is
        intentionally absent because it systematically understates larger
        units.
        """
        empty = {
            "monthly_rent": None,
            "rent_source": "no rent data",
            "rent_basis": "none",
            "rent_confidence": "none",
            "rent_sample_count": 0,
            "rent_data_as_of": "",
            "rent_psf": None,
        }
        if not project_name:
            return empty

        if bedrooms is not None:
            exact = self.exact.get((project_name, int(bedrooms)))
            if exact and exact.get("median_rent"):
                count = int(exact.get("listing_count") or 0)
                confidence = "high" if count >= 5 else ("medium" if count >= 2 else "low")
                psf = exact.get("median_rent_psf")
                return {
                    "monthly_rent": float(exact["median_rent"]),
                    "rent_source": f"{project_name} {int(bedrooms)}BR median (n={count})",
                    "rent_basis": "bedroom_median",
                    "rent_confidence": confidence,
                    "rent_sample_count": count,
                    "rent_data_as_of": exact.get("scraped_at") or "",
                    "rent_psf": float(psf) if psf else None,
                }

            stats = self.stats.get(project_name)
            if (
                stats and stats.get("median_rent_psf") and area_sqft
                and int(bedrooms) <= self.max_psf_fallback_bedrooms
            ):
                count = int(stats.get("listing_count") or 0)
                if count >= self.min_psf_comparables:
                    estimate = float(stats["median_rent_psf"]) * float(area_sqft)
                    if MIN_MONTHLY_RENT <= estimate <= MAX_MONTHLY_RENT:
                        return {
                            "monthly_rent": round(estimate, 2),
                            "rent_source": (
                                f"{project_name} rent PSF median × {float(area_sqft):,.0f} sqft "
                                f"(n={count})"
                            ),
                            "rent_basis": "psf_fallback",
                            "rent_confidence": "medium" if count >= 10 else "low",
                            "rent_sample_count": count,
                            "rent_data_as_of": stats.get("scraped_at") or "",
                            "rent_psf": float(stats["median_rent_psf"]),
                        }
            return empty

        # Unknown bedroom count: project-wide median is the only option.
        stats = self.stats.get(project_name)
        if stats and stats.get("median_rent"):
            count = int(stats.get("listing_count") or 0)
            if count >= 2:
                return {
                    "monthly_rent": float(stats["median_rent"]),
                    "rent_source": f"{project_name} project median (n={count})",
                    "rent_basis": "project_median",
                    "rent_confidence": "low",
                    "rent_sample_count": count,
                    "rent_data_as_of": stats.get("scraped_at") or "",
                    "rent_psf": float(stats["median_rent_psf"]) if stats.get("median_rent_psf") else None,
                }
        return empty


def get_rent_for_sale_listing(
    project_name: str,
    bedrooms: int | None,
    db_path: str,
    config: Mapping[str, Any] | None = None,
    sale_area_sqft: float | None = None,
) -> tuple[float | None, str]:
    """Backward-compatible wrapper around :class:`RentLookup`."""
    cfg = (config or {}).get("rent", {})
    lookup = RentLookup(
        db_path,
        min_psf_comparables=int(cfg.get("min_psf_comparables", 3)),
        max_psf_fallback_bedrooms=int(cfg.get("psf_fallback_max_bedrooms", 3)),
    )
    result = lookup.lookup(project_name, bedrooms, sale_area_sqft)
    return result["monthly_rent"], result["rent_source"]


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
