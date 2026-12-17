#!/usr/bin/env python3
"""Stage-2 listing-detail inspection and selective DeepSeek verification.

Deterministic checks run first. This module only fetches detail pages for a
budgeted candidate set and only calls an LLM for ambiguous, financially
attractive listings. DeepSeek is not assumed to have web browsing; a separate
search provider (Brave Search) is used only when explicitly configured.

No API key is ever hardcoded. Missing credentials/servers/budgets degrade
gracefully to deterministic-only results.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Mapping

import requests
from bs4 import BeautifulSoup

import history as history_mod
import pg_common as pgb
import price_semantics as price_sem
from portal_access import PortalAccessRestricted
import segments

log = logging.getLogger(__name__)

ALLOWED_AI_CLASSIFICATIONS = {
    "REAL", "UNVERIFIED", "LIKELY_FAKE", "LELONG",
    "ROOM_OR_PARTIAL", "MISREPRESENTED", "INSUFFICIENT_DATA",
}
AI_PROMPT_VERSION_FALLBACK = "v3.0"

# Explicit per-field detail evidence states (v3.1.1).  A live detail page that
# simply has no *detected* mismatch is not field-level evidence.  Missing
# mandatory attributes must remain MISSING and prevent DETAIL_FIELDS_MATCHED.
FIELD_MATCHED = "MATCHED"
FIELD_MISMATCHED = "MISMATCHED"
FIELD_MISSING = "MISSING"
FIELD_NOT_APPLICABLE = "NOT_APPLICABLE"
FIELD_STATES = {FIELD_MATCHED, FIELD_MISMATCHED, FIELD_MISSING, FIELD_NOT_APPLICABLE}

# Fields that must all be MATCHED before DETAIL_FIELDS_MATCHED may be claimed.
DETAIL_MANDATORY_FIELDS = (
    "observed_listing_id",
    "canonical_project_identity",
    "geographic_identity",
    "transaction_type",
    "whole_unit_price_semantics",
    "currency",
    "price",
    "floor_area",
    "area_unit",
    "bedrooms",
    "layout_unit_type",
    "detail_status",
)

_BROWSER_BLOCK_MARKERS = re.compile(
    r"(?i)(?:captcha|verify\s+you\s+are\s+(?:a\s+)?human|cloudflare|"
    r"access\s+denied|request\s+blocked|too\s+many\s+requests|bot\s+detection|"
    r"just\s+a\s+moment)"
)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _strip_html(value: Any) -> str:
    text = str(value or "")
    if not text:
        return ""
    try:
        soup = BeautifulSoup(text, "lxml")
        return re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
    except Exception:
        return re.sub(r"<[^>]+>", " ", text)


def _details_metatable(data: Mapping[str, Any]) -> list[str]:
    items = (data.get("detailsData", {}) or {}).get("metatable", {}).get("items", [])
    return [str(item.get("value")) for item in items if isinstance(item, dict) and item.get("value")]


def extract_listing_detail(
    html: str, *, url: str, final_url: str, listing_id: Any,
    http_status: int = 200, fetched_at: str | None = None,
    source: str = "PropertyGuru listing page",
) -> dict[str, Any]:
    """Parse a listing detail page into retained structured evidence.

    The parse outcome distinguishes: an active page with an explicit
    statusCode, an actual removal, a redirect to a project/search page, a
    wrong listing identity, a parser/schema failure and a blocked request.
    Missing ``statusCode`` never implies active.
    """
    fetched_at = fetched_at or _utc_now()
    content_hash = hashlib.sha256((html or "").encode("utf-8", errors="ignore")).hexdigest()
    base: dict[str, Any] = {
        "listing_id": listing_id,
        "requested_listing_id": listing_id,
        "observed_listing_id": None,
        "url": url,
        "final_url": final_url,
        "http_status": http_status,
        "fetched_at": fetched_at,
        "status": "fetch_failed",
        "outcome": "FETCH_FAILED",
        "error": "",
        "source": source,
        "content_hash": content_hash,
        "title": "",
        "headline": "",
        "description": "",
        "badges": [],
        "features": [],
        "details_json": "",
        "agent": {},
        "price_data": {},
        "price_details": {},
        "currency": "",
        "payment_frequency": "",
        "price_semantic_type": "",
        "price_semantic_status": "",
        "price_parser_reasons": "",
        "property_name": "",
        "floor_area": None,
        "floor_area_sqft": None,
        "floor_area_source_value": None,
        "floor_area_source_unit": "",
        "floor_area_unit_status": "unknown",
        "bedrooms": None,
        "bedrooms_raw": "",
        "bedrooms_status": "unknown",
        "bathrooms": None,
        "price": None,
        "listing_type": "",
        "transaction_kind": "",
        "property_type": "",
        "detailed_layout_type": "",
        "studio_or_room_text": "",
        "agent_agency": "",
        "agent_license": "",
        "agent_verified": None,
        "region_text": "",
        "district_text": "",
        "postcode": "",
        "geographic_identity": {},
    }
    if http_status != 200:
        if http_status in {404, 410}:
            base["status"] = "inactive"
            base["outcome"] = "REMOVED"
        elif http_status in {401, 403, 429, 451}:
            base["status"] = "fetch_failed"
            base["outcome"] = "BLOCKED"
            base["error"] = f"http_{http_status}"
        else:
            base["status"] = "fetch_failed"
            base["outcome"] = "FETCH_FAILED"
            base["error"] = f"http_{http_status}"
        return base
    page_data, _ = pgb.extract_page_payload(html)
    if not page_data:
        # A missing Next.js payload is a parser/blocking failure, not evidence
        # that the listing was removed.
        base["status"] = "fetch_failed"
        if _BROWSER_BLOCK_MARKERS.search(html or ""):
            base["outcome"] = "BLOCKED"
            base["error"] = "blocked_page_no_next_data"
        else:
            base["outcome"] = "PARSER_ERROR"
            base["error"] = "no_next_data_or_parse_failure"
        return base
    data = page_data.get("data", {}) or {}
    listing = data.get("listingData") or {}
    if not listing:
        # A parsed page without listingData is a redirect/project page, not a
        # removal and not a live listing detail.
        base["status"] = "inactive"
        base["outcome"] = "REDIRECTED"
        base["error"] = "no_listing_data"
        return base
    live_id = listing.get("listingId")
    base["observed_listing_id"] = live_id
    if live_id in (None, ""):
        base["status"] = "fetch_failed"
        base["outcome"] = "PARSER_ERROR"
        base["error"] = "missing_listing_id"
        return base
    if str(live_id) != str(listing_id):
        base["status"] = "inactive"
        base["outcome"] = "WRONG_LISTING_IDENTITY"
        base["error"] = "observed_listing_id_differs"
        return base
    status_code = str(listing.get("statusCode") or "").strip().upper()
    if not status_code:
        # Missing statusCode is not evidence of an active listing.
        base["status"] = "status_unknown"
        base["outcome"] = "STATUS_UNKNOWN"
        base["error"] = "missing_status_code"
    elif status_code != "ACT":
        base["status"] = "inactive"
        base["outcome"] = "REMOVED"
        base["error"] = f"status_code_{status_code}"
        return base
    if "/property-listing/" not in str(final_url or "") and "/property-for-sale/" in str(final_url or ""):
        base["status"] = "inactive"
        base["outcome"] = "REDIRECTED"
        return base

    description_data = data.get("descriptionBlockData") or {}
    headline = str(description_data.get("subtitle") or "")
    description = _strip_html(description_data.get("description") or "")
    description_title = str(description_data.get("title") or "")
    badges = listing.get("badges") or data.get("badges") or []
    if isinstance(badges, dict):
        badges = list(badges.values())
    features = listing.get("listingFeatures") or []
    metatable = _details_metatable(data)
    details_json = _json({
        "details": metatable,
        "listingFeatures": features,
        "propertyOverview": data.get("propertyOverviewData", {}),
        "detailsData": data.get("detailsData", {}),
        "amenities": (data.get("amenitiesData", {}) or {}).get("data", []),
        "facilities": (data.get("facilitiesData", {}) or {}).get("data", []),
    })
    agent = listing.get("agent") or {}
    price = listing.get("price")
    price_pretty = listing.get("pricePretty")
    price_type = (
        (data.get("propertyOverviewData", {}) or {})
        .get("propertyInfo", {})
        .get("price", {})
        .get("priceType")
    )
    price_data = {
        "price": price,
        "pricePretty": price_pretty,
        "priceType": price_type,
        "regionText": listing.get("regionText"),
        "districtText": listing.get("districtText"),
        "postcode": listing.get("postcode"),
    }

    listing_type = str(listing.get("listingType") or "").upper()
    if listing_type in {"SALE", "NEW"}:
        transaction_kind = "sale"
    elif listing_type in {"RENT", "RENTAL"}:
        transaction_kind = "rent"
    else:
        transaction_kind = ""
    price_purpose = "rent" if transaction_kind == "rent" else "sale"
    details_entry = {"listingData": dict(listing)}
    if price_type:
        additional = dict(details_entry["listingData"].get("additionalData") or {})
        additional.setdefault("priceType", price_type)
        details_entry["listingData"]["additionalData"] = additional
    try:
        detail_price = price_sem.parse_price_details(
            details_entry, listing_purpose=price_purpose, observed_at=fetched_at,
        )
    except Exception as exc:  # parser/schema failure must never raise
        log.warning("Detail price parse failed for %s: %s", listing_id, exc)
        detail_price = {
            "price": None, "currency": "", "payment_frequency": "",
            "price_semantic_type": "", "price_semantic_status": "",
            "price_parser_reasons": f"detail_price_parse_error:{exc}",
        }

    parsed_features = {}
    try:
        parsed_features = pgb.parse_listing_features(features)
    except Exception:
        parsed_features = {}
    raw_floor_area = listing.get("floorArea")
    area_candidates: list[dict[str, Any]] = []

    def _add_area(text: Any) -> None:
        parsed = pgb.parse_area_text(str(text or ""))
        if parsed.get("area_sqft") is not None:
            area_candidates.append(parsed)

    if parsed_features.get("area_sqft") is not None:
        area_candidates.append({
            "area_sqft": parsed_features.get("area_sqft"),
            "area_source_value": parsed_features.get("area_source_value"),
            "area_source_unit": parsed_features.get("area_source_unit") or "",
            "area_unit_status": parsed_features.get("area_unit_status") or "unknown",
        })
    # PropertyGuru detail pages frequently carry the area only in the
    # structured amenities or the details metatable, not floorArea/features.
    overview = (data.get("propertyOverviewData", {}) or {}).get("propertyInfo", {}) or {}
    for amenity in overview.get("amenities") or []:
        if not isinstance(amenity, Mapping):
            continue
        unit = str(amenity.get("unit") or "")
        value = amenity.get("value")
        if value in (None, "") or not unit:
            continue
        if any(token in unit.lower() for token in (
            "sq", "sqft", "m2", "m²", "beds", "bath",
        )):
            _add_area(f"{value} {unit}")
    for item in (data.get("detailsData", {}) or {}).get("metatable", {}).get("items", []) or []:
        if isinstance(item, Mapping):
            text = str(item.get("value") or "")
            if re.search(r"(?i)floor\s*area|\bsq\.?\s*ft\b|\bsq\.?\s*m\b", text):
                _add_area(text)
    if not area_candidates and raw_floor_area not in (None, ""):
        parsed_raw = pgb.parse_area_text(str(raw_floor_area))
        if parsed_raw.get("area_sqft") is not None:
            area_candidates.append(parsed_raw)
    floor_area_source_value = None
    floor_area_unit_status = "unknown"
    floor_area_source_unit = ""
    floor_area_sqft = None
    if area_candidates:
        chosen = area_candidates[0]
        # Prefer a candidate whose source value matches the structured
        # floorArea field, when present.
        if raw_floor_area not in (None, ""):
            try:
                raw_numeric = float(raw_floor_area)
            except (TypeError, ValueError):
                raw_numeric = None
            if raw_numeric is not None:
                for candidate in area_candidates:
                    source_value = candidate.get("area_source_value")
                    if source_value is not None and abs(
                        float(source_value) - raw_numeric
                    ) <= max(1.0, raw_numeric * 0.02):
                        chosen = candidate
                        break
        floor_area_source_value = chosen.get("area_source_value")
        floor_area_unit_status = chosen.get("area_unit_status") or "unknown"
        floor_area_source_unit = chosen.get("area_source_unit") or ""
        floor_area_sqft = chosen.get("area_sqft")
        for candidate in area_candidates[1:]:
            candidate_sqft = candidate.get("area_sqft")
            if (
                candidate_sqft is not None
                and floor_area_sqft is not None
                and abs(float(candidate_sqft) - float(floor_area_sqft))
                > max(10.0, float(floor_area_sqft) * 0.05)
            ):
                floor_area_sqft = None
                floor_area_unit_status = "conflict"
                break
    elif raw_floor_area not in (None, ""):
        parsed_raw = pgb.parse_area_text(str(raw_floor_area))
        floor_area_source_value = parsed_raw.get("area_source_value")
        floor_area_source_unit = parsed_raw.get("area_source_unit") or ""
        floor_area_unit_status = parsed_raw.get("area_unit_status") or "unknown"
        floor_area_sqft = parsed_raw.get("area_sqft")
        if floor_area_sqft is None and floor_area_unit_status == "unknown":
            # A numeric structured floor area without a unit cannot be
            # validated as sqft.
            try:
                numeric = float(raw_floor_area)
            except (TypeError, ValueError):
                numeric = None
            if numeric is not None and math.isfinite(numeric):
                floor_area_source_value = numeric
    if floor_area_unit_status not in {
        "sqft", "sqm_converted", "unknown", "invalid", "conflict",
    }:
        floor_area_unit_status = "unknown"
    if (
        raw_floor_area not in (None, "")
        and floor_area_source_value not in (None, "")
        and floor_area_unit_status in {"sqft", "sqm_converted"}
    ):
        try:
            structured_area = float(raw_floor_area)
        except (TypeError, ValueError):
            structured_area = None
        if structured_area is not None and abs(
            structured_area - float(floor_area_source_value)
        ) > max(10.0, float(floor_area_source_value) * 0.05):
            # Conflicting structured and displayed floor areas: retain the
            # raw values but do not silently choose one as validated sqft.
            floor_area_sqft = None
            floor_area_unit_status = "conflict"

    raw_bedrooms = listing.get("bedrooms")
    bedroom_evidence = pgb.parse_bedroom_text(str(raw_bedrooms) if raw_bedrooms is not None else "")
    bedrooms = bedroom_evidence["bedrooms"]
    bedrooms_status = bedroom_evidence["bedrooms_status"]
    bedrooms_raw = bedroom_evidence["bedrooms_raw"]
    if bedrooms is None and parsed_features.get("bedrooms") is not None:
        bedrooms = parsed_features.get("bedrooms")
        bedrooms_raw = parsed_features.get("bedrooms_raw", bedrooms_raw)
        bedrooms_status = parsed_features.get("bedrooms_status", bedrooms_status)
    if bedrooms is None:
        for amenity in overview.get("amenities") or []:
            if not isinstance(amenity, Mapping):
                continue
            unit = str(amenity.get("unit") or "").lower()
            value = amenity.get("value")
            if value in (None, "") or "bed" not in unit:
                continue
            parsed_bedroom = pgb.parse_bedroom_text(str(value))
            if parsed_bedroom.get("bedrooms") is not None:
                bedrooms = parsed_bedroom["bedrooms"]
                bedrooms_raw = parsed_bedroom.get("bedrooms_raw", str(value))
                bedrooms_status = parsed_bedroom.get("bedrooms_status", "known")
                break
    studio_text = str(listing.get("studioOrRoomText") or "")
    if bedrooms is None and "studio" in studio_text.lower():
        bedrooms, bedrooms_status = 0, "studio"
    if isinstance(raw_bedrooms, (int, float)) and not isinstance(raw_bedrooms, bool):
        numeric_bedrooms = float(raw_bedrooms)
        if math.isfinite(numeric_bedrooms):
            if numeric_bedrooms.is_integer() and numeric_bedrooms >= 0:
                bedrooms = int(numeric_bedrooms)
                bedrooms_status = "studio" if bedrooms == 0 else "known"
                bedrooms_raw = bedrooms_raw or str(raw_bedrooms)
            else:
                bedrooms = None
                bedrooms_status = "non_integral"
                bedrooms_raw = str(raw_bedrooms)

    region_text = str(
        listing.get("regionText")
        or (listing.get("additionalData") or {}).get("regionText")
        or (listing.get("additionalData") or {}).get("region")
        or ""
    ).strip()
    district_text = str(
        listing.get("districtText")
        or (listing.get("additionalData") or {}).get("districtText")
        or ""
    ).strip()
    postcode = str(
        listing.get("postcode")
        or (listing.get("additionalData") or {}).get("postcode")
        or ""
    ).strip()
    property_type = str(parsed_features.get("property_type") or listing.get("propertyType") or "")
    layout_text = " ".join(str(v or "") for v in (
        listing.get("unitType"), listing.get("localizedTitle"),
        listing.get("title"), studio_text, property_type,
    )).lower()
    detailed_layout = ""
    for token, label in (
        ("dual key", "dual_key"), ("dual-key", "dual_key"), ("duplex", "duplex"),
        ("penthouse", "penthouse"), ("soho", "soho"),
    ):
        if token in layout_text:
            detailed_layout = label
            break
    if not detailed_layout and bedrooms == 0:
        detailed_layout = "studio"

    base.update({
        "status": "active" if status_code == "ACT" else "status_unknown",
        "outcome": "ACTIVE" if status_code == "ACT" else "STATUS_UNKNOWN",
        "title": listing.get("propertyName") or listing.get("localizedTitle") or description_title,
        "headline": headline,
        "description": description,
        "badges": badges if isinstance(badges, list) else _json(badges),
        "features": features,
        "details_json": details_json,
        "agent": agent,
        "price_data": price_data,
        "price_details": detail_price,
        "currency": str(detail_price.get("currency") or ""),
        "payment_frequency": str(detail_price.get("payment_frequency") or ""),
        "price_semantic_type": str(detail_price.get("price_semantic_type") or ""),
        "price_semantic_status": str(detail_price.get("price_semantic_status") or ""),
        "price_parser_reasons": str(detail_price.get("price_parser_reasons") or ""),
        "property_name": listing.get("propertyName") or "",
        "floor_area": raw_floor_area,
        "floor_area_sqft": floor_area_sqft,
        "floor_area_source_value": floor_area_source_value,
        "floor_area_source_unit": floor_area_source_unit,
        "floor_area_unit_status": floor_area_unit_status,
        "bedrooms": bedrooms,
        "bedrooms_raw": bedrooms_raw,
        "bedrooms_status": bedrooms_status,
        "bathrooms": listing.get("bathrooms"),
        "price": price,
        "price_pretty": price_pretty,
        "price_type": price_type,
        "listing_type": listing_type,
        "transaction_kind": transaction_kind,
        "property_type": property_type,
        "detailed_layout_type": detailed_layout,
        "studio_or_room_text": listing.get("studioOrRoomText") or "",
        "tenure": listing.get("tenure") or "",
        "region_text": region_text,
        "district_text": district_text,
        "postcode": postcode,
        "geographic_identity": {
            "region_text": region_text,
            "district_text": district_text,
            "postcode": postcode,
            "source": "detail_page",
        },
        "agent_agency": str(agent.get("agencyName") or agent.get("agency") or "") if isinstance(agent, dict) else "",
        "agent_license": str(agent.get("license") or "") if isinstance(agent, dict) else "",
        "agent_verified": agent.get("isVerified") if isinstance(agent, dict) else None,
        "canonical_project_id": (data.get("listingData", {}) or {}).get("canonical_project_id"),
    })
    return base


def fetch_listing_detail(
    url: str, listing_id: Any, scraper: Any, *,
    timeout: int = 30, source: str = "PropertyGuru listing page",
) -> dict[str, Any]:
    """Fetch one listing page and parse it; never raise on network errors."""
    fetched_at = _utc_now()
    try:
        response = scraper.get(url, timeout=timeout)
        return extract_listing_detail(
            response.text, url=url, final_url=str(getattr(response, "url", url)),
            listing_id=listing_id, http_status=int(getattr(response, "status_code", 0)),
            fetched_at=fetched_at, source=source,
        )
    except PortalAccessRestricted:
        raise
    except Exception as exc:
        log.warning("Detail fetch failed for %s: %s", listing_id, exc)
        return {
            "listing_id": listing_id, "url": url, "final_url": "",
            "http_status": 0, "fetched_at": fetched_at, "status": "fetch_failed",
            "source": source, "content_hash": "", "error": str(exc),
        }


def cached_detail_payload(detail: Mapping[str, Any]) -> dict[str, Any]:
    """Normalise a history cache payload into the fields credibility expects."""
    payload = dict(detail)
    if "payload" in payload and isinstance(payload["payload"], Mapping):
        merged = dict(payload["payload"])
        merged.setdefault("fetched_at", payload.get("fetched_at"))
        merged.setdefault("status", payload.get("status"))
        return merged
    return payload


def details_by_listing(rows: list[dict[str, Any]], details: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        lid = str(row.get("listing_id"))
        for detail in details:
            if str(detail.get("listing_id")) == lid:
                by_id[lid] = detail
    return by_id


class AICallBudget:
    """Simple run-scoped API-call budget (counts HTTP attempts)."""

    def __init__(self, max_calls: int = 0):
        self.max_calls = int(max_calls)
        self.attempts = 0
        self.successes = 0

    @property
    def remaining(self) -> int:
        return max(0, self.max_calls - self.attempts) if self.max_calls > 0 else 10**9

    def consume(self) -> bool:
        if self.max_calls > 0 and self.attempts >= self.max_calls:
            return False
        self.attempts += 1
        return True


class WebSearchClient:
    """Optional Brave Search adapter. Disabled unless configured."""

    def __init__(self, config: Mapping[str, Any], history_db: str | None = None):
        cfg = config.get("verification", {}).get("ai", {}).get("web_search", {})
        self.enabled = bool(cfg.get("enabled", False))
        self.provider = str(cfg.get("provider", "brave"))
        self.api_key = os.getenv(str(cfg.get("api_key_env", "BRAVE_SEARCH_API_KEY")), "")
        self.max_results = int(cfg.get("max_results", 5))
        self.history_db = history_db

    @property
    def available(self) -> bool:
        return self.enabled and bool(self.api_key) and self.provider == "brave"

    def search(self, query: str, session: requests.Session | None = None) -> list[dict[str, Any]]:
        if not self.available:
            return []
        cache_key = hashlib.sha256(
            f"brave|{query}|{self.max_results}".encode("utf-8")
        ).hexdigest()
        if self.history_db:
            conn = __import__("sqlite3").connect(self.history_db)
            try:
                row = conn.execute(
                    "SELECT results_json FROM web_search_cache WHERE cache_key = ?",
                    (cache_key,),
                ).fetchone()
                if row:
                    return json.loads(row[0])
            except Exception:
                pass
            finally:
                conn.close()
        session = session or requests
        try:
            response = session.get(
                "https://api.search.brave.com/res/v1/web/search",
                headers={"X-Subscription-Token": self.api_key, "Accept": "application/json"},
                params={"q": query, "count": self.max_results},
                timeout=20,
            )
            response.raise_for_status()
            raw = response.json().get("web", {}).get("results", [])
            results = [
                {
                    "title": item.get("title", ""),
                    "url": item.get("url", ""),
                    "description": item.get("description", ""),
                }
                for item in raw[: self.max_results]
            ]
            if self.history_db:
                history_mod.cache_web_search(self.history_db, cache_key, query, self.provider, results)
            return results
        except Exception as exc:
            log.warning("Web search failed for %r: %s", query, exc)
            return []


class DeepSeekClient:
    """Small, retrying, JSON-only DeepSeek client with content-hash cache."""

    def __init__(
        self,
        config: Mapping[str, Any],
        history_db: str | None = None,
        *,
        session: requests.Session | Any | None = None,
        sleep_func=time.sleep,
    ):
        ai_cfg = config.get("verification", {}).get("ai", {})
        self.enabled = bool(ai_cfg.get("enabled", True))
        self.api_key_env = str(ai_cfg.get("api_key_env", "DEEPSEEK_API_KEY"))
        self.api_key = os.getenv(self.api_key_env, "")
        self.base_url = str(ai_cfg.get("base_url", "https://api.deepseek.com")).rstrip("/")
        self.model = str(ai_cfg.get("model", "deepseek-chat"))
        self.timeout = int(ai_cfg.get("timeout_seconds", 60))
        # Corporate TLS-interception proxies often expose a CA bundle that is
        # trusted by the OS but absent from requests' certifi bundle.
        self.ca_bundle = (
            ai_cfg.get("ca_bundle") or os.getenv("REQUESTS_CA_BUNDLE")
            or os.getenv("SSL_CERT_FILE") or None
        )
        self.max_retries = int(ai_cfg.get("max_retries", 2))
        self.max_tokens = int(ai_cfg.get("max_tokens", 1000))
        self.temperature = float(ai_cfg.get("temperature", 0))
        self.prompt_version = str(ai_cfg.get("prompt_version", AI_PROMPT_VERSION_FALLBACK))
        self.budget = AICallBudget(int(ai_cfg.get("max_calls_per_run", 0)))
        self.session = session or requests
        self.sleep = sleep_func
        self.history_db = history_db
        self.last_error = ""

    @property
    def available(self) -> bool:
        return self.enabled and bool(self.api_key)

    def _endpoint(self) -> str:
        return f"{self.base_url}/chat/completions"

    def _system_prompt(self) -> str:
        return (
            "You are a skeptical Malaysian property due-diligence analyst. "
            "Use only the supplied listing data, structured evidence, comparable "
            "prices and optional search results. Do not assume that you can browse. "
            "An active URL does not prove a unit is genuinely available at the "
            "advertised price. Do not invent evidence or confirm authenticity "
            "without supporting information. Return ONLY a JSON object with keys: "
            "classification (one of REAL, UNVERIFIED, LIKELY_FAKE, LELONG, "
            "ROOM_OR_PARTIAL, MISREPRESENTED, INSUFFICIENT_DATA), confidence (0-1), "
            "detected_red_flags (array of strings), evidence (array of strings), "
            "corrected_price_if_supported (number or null), source_urls (array of "
            "URLs), recommended_action (PROCEED, MANUAL_VERIFY, or STOP)."
        )

    def build_prompt(
        self, row: Mapping[str, Any], detail: Mapping[str, Any] | None = None,
        *, web_results: list[dict[str, Any]] | None = None,
    ) -> str:
        risk_evidence = row.get("risk_evidence") or ""
        if isinstance(risk_evidence, str):
            try:
                risk_evidence = json.loads(risk_evidence)
            except Exception:
                risk_evidence = {"raw": risk_evidence[:4000]}
        if isinstance(risk_evidence, dict):
            # checked_at changes each run and must not invalidate AI caching.
            risk_evidence = {
                key: value for key, value in risk_evidence.items()
                if key != "checked_at"
            }
        payload = {
            "listing": {
                "listing_id": row.get("listing_id"),
                "url": row.get("url") or row.get("listing_url"),
                "project_name": row.get("project_name"),
                "title": (detail or {}).get("title") or row.get("listing_title"),
                "headline": (detail or {}).get("headline") or row.get("listing_headline"),
                "description": str(
                    (detail or {}).get("description") or row.get("listing_description") or ""
                )[:5000],
                "address": row.get("address"),
                "state": row.get("state"),
                "price": row.get("price"),
                "area_sqft": row.get("area_sqft"),
                "bedrooms": row.get("bedrooms"),
                "bathrooms": row.get("bathrooms"),
                "build_year": row.get("build_year"),
                "property_type": row.get("property_type"),
                "tenure": row.get("tenure"),
                "agent": row.get("listing_agent") or (detail or {}).get("agent"),
                "listing_status": row.get("listing_status"),
                "live_price": row.get("live_price"),
                "sale_scraped_at": row.get("sale_scraped_at"),
            },
            "evidence": {
                "credibility_score": row.get("credibility_score"),
                "risk_level": row.get("risk_level"),
                "risk_reasons": row.get("risk_reasons"),
                "risk_evidence": risk_evidence,
                "comparable_price": row.get("comparable_price"),
                "comparable_psf": row.get("comparable_psf"),
                "price_anomaly_pct": row.get("price_anomaly_pct"),
                "rent_estimate": row.get("monthly_rent"),
                "rent_source": row.get("rent_source"),
                "rent_confidence": row.get("rent_confidence"),
                "gross_yield_pct": row.get("gross_yield_pct"),
                "net_yield_pct": row.get("net_yield_pct"),
                "cash_on_cash_return_pct": row.get("cash_on_cash_return_pct"),
                "net_worth_monthly": row.get("net_worth_monthly"),
            },
            "web_search_results": web_results or [],
            "instructions": (
                "Assess whether this is a real, currently available, properly "
                "described sale listing; identify lelong/auction, fake, bait, "
                "room/partial or misrepresented data; verify whether rent/yield "
                "evidence is plausible; and return the required JSON. Use "
                "MANUAL_VERIFY when evidence is insufficient."
            ),
        }
        return json.dumps(payload, ensure_ascii=False, default=str)

    @staticmethod
    def _validated_response(raw: Any) -> dict[str, Any] | None:
        if not isinstance(raw, dict):
            return None
        classification = str(raw.get("classification") or "").upper()
        if classification not in ALLOWED_AI_CLASSIFICATIONS:
            return None
        try:
            confidence = float(raw.get("confidence"))
        except (TypeError, ValueError):
            return None
        confidence = max(0.0, min(1.0, confidence))
        flags = raw.get("detected_red_flags") or []
        evidence = raw.get("evidence") or []
        if not isinstance(flags, list) or not isinstance(evidence, list):
            return None
        action = str(raw.get("recommended_action") or "MANUAL_VERIFY").upper()
        if action not in {"PROCEED", "MANUAL_VERIFY", "STOP"}:
            action = "MANUAL_VERIFY"
        corrected = raw.get("corrected_price_if_supported")
        if corrected in (None, ""):
            corrected_value = None
        else:
            try:
                corrected_value = float(corrected)
                if corrected_value <= 0:
                    corrected_value = None
            except (TypeError, ValueError):
                corrected_value = None
        sources = raw.get("source_urls") or []
        if not isinstance(sources, list):
            sources = [str(sources)]
        return {
            "classification": classification,
            "confidence": confidence,
            "detected_red_flags": [str(x) for x in flags[:30]],
            "evidence": [str(x) for x in evidence[:30]],
            "corrected_price_if_supported": corrected_value,
            "source_urls": [str(x) for x in sources[:20]],
            "recommended_action": action,
        }

    def call(
        self, row: Mapping[str, Any], detail: Mapping[str, Any] | None = None, *,
        content_hash: str | None = None, web_results: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if not self.available:
            self.last_error = f"{self.api_key_env} not configured"
            return {"error": "api_not_configured", "classification": "UNVERIFIED",
                    "confidence": 0.0, "detected_red_flags": [], "evidence": [],
                    "corrected_price_if_supported": None, "source_urls": [],
                    "recommended_action": "MANUAL_VERIFY", "_meta": {"called": False}}
        prompt = self.build_prompt(row, detail, web_results=web_results)
        hash_material = "|".join(str(x) for x in (
            self.model, self.prompt_version, content_hash or "",
            row.get("listing_id"),
            json.dumps(web_results or [], sort_keys=True, default=str),
        ))
        cache_key = hashlib.sha256(hash_material.encode("utf-8")).hexdigest()
        if self.history_db:
            cached = history_mod.get_ai_cache(self.history_db, cache_key)
            if not cached:
                cached = history_mod.get_ai_cache_by_content(
                    self.history_db, listing_id=row.get("listing_id"),
                    content_hash=content_hash, provider="deepseek",
                    model=self.model, prompt_version=self.prompt_version,
                )
            if not cached and not content_hash:
                cached = history_mod.get_ai_cache_by_listing(
                    self.history_db, listing_id=row.get("listing_id"),
                    provider="deepseek", model=self.model,
                    prompt_version=self.prompt_version,
                )
            if cached:
                cached["_meta"] = {"called": False, "cache": True, **cached.get("_cache", {})}
                return cached

        last_error = ""
        for attempt in range(self.max_retries + 1):
            if not self.budget.consume():
                self.last_error = "api_budget_exhausted"
                return {"error": "api_budget_exhausted", "classification": "UNVERIFIED",
                        "confidence": 0.0, "detected_red_flags": [], "evidence": [],
                        "corrected_price_if_supported": None, "source_urls": [],
                        "recommended_action": "MANUAL_VERIFY",
                        "_meta": {"called": False, "budget_exhausted": True}}
            try:
                request_kwargs = {"verify": self.ca_bundle} if self.ca_bundle else {}
                response = self.session.post(
                    self._endpoint(),
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    **request_kwargs,
                    json={
                        "model": self.model,
                        "messages": [
                            {"role": "system", "content": self._system_prompt()},
                            {"role": "user", "content": prompt},
                        ],
                        "temperature": self.temperature,
                        "max_tokens": self.max_tokens,
                        "response_format": {"type": "json_object"},
                    },
                    timeout=self.timeout,
                )
                if getattr(response, "status_code", 500) in {429, 500, 502, 503, 504}:
                    last_error = f"HTTP {response.status_code}"
                    if attempt < self.max_retries:
                        self.sleep(min(2 ** attempt, 8))
                        continue
                    break
                response.raise_for_status()
                data = response.json()
                content = data["choices"][0]["message"]["content"]
                parsed = json.loads(content)
                validated = self._validated_response(parsed)
                if not validated:
                    last_error = "invalid JSON schema"
                    break
                self.budget.successes += 1
                if self.history_db:
                    history_mod.put_ai_cache(
                        self.history_db, cache_key, listing_id=row.get("listing_id"),
                        provider="deepseek", model=self.model,
                        prompt_version=self.prompt_version,
                        content_hash=content_hash or "",
                        response=validated, source_urls=validated["source_urls"],
                    )
                validated["_meta"] = {
                    "called": True, "cache": False, "model": self.model,
                    "attempts": attempt + 1,
                }
                return validated
            except Exception as exc:
                last_error = str(exc)
                if attempt < self.max_retries:
                    self.sleep(min(2 ** attempt, 8))
                    continue
                break
        self.last_error = last_error
        log.warning("DeepSeek verification failed for listing %s: %s", row.get("listing_id"), last_error)
        return {"error": last_error or "api_error", "classification": "UNVERIFIED",
                "confidence": 0.0, "detected_red_flags": [], "evidence": [],
                "corrected_price_if_supported": None, "source_urls": [],
                "recommended_action": "MANUAL_VERIFY", "_meta": {"called": False}}


def fetch_details(
    rows: list[dict[str, Any]], listing_ids: list[Any], scraper: Any,
    config: Mapping[str, Any], history_db: str,
    *, stats: dict[str, Any] | None = None, max_requests: int | None = None,
) -> dict[str, Any]:
    """Fetch/cache detail pages for selected IDs; returns {listing_id: detail}.

    The configured total request budget covers cache-miss requests, retries
    and fallback attempts.  Cache reuse is not a network request.  Actual
    requests and unique retained evidence records are reported separately.
    """
    detail_cfg = config.get("verification", {}).get("detail", {})
    ttl = int(detail_cfg.get("cache_ttl_days", 30))
    timeout = int(detail_cfg.get("timeout_seconds", 30))
    delay = max(
        float(detail_cfg.get("request_delay_seconds", 0.5)),
        float(
            config.get("shortlist", {}).get(
                "verification_delay_seconds", 0.0
            )
        ),
    )
    refresh = bool(detail_cfg.get("refresh_cache", False))
    max_retries = max(0, int(detail_cfg.get("max_retries", 0)))
    user_agent = str(detail_cfg.get("user_agent") or "").strip()
    if user_agent and hasattr(scraper, "headers"):
        try:
            scraper.headers["User-Agent"] = user_agent
        except Exception:
            pass
    by_id = {str(row.get("listing_id")): row for row in rows}
    found: dict[str, dict[str, Any]] = {}
    deduped_ids = list(dict.fromkeys(listing_ids))
    budget_limit = int(
        detail_cfg.get(
            "max_total_checks",
            config.get("shortlist", {}).get("max_verification_checks", 0),
        )
    )
    if max_requests is not None:
        budget_limit = min(budget_limit, max(0, int(max_requests)))
    stats_out = stats if stats is not None else {}
    stats_out.setdefault("selected_ids", len(deduped_ids))
    stats_out.setdefault("network_requests", 0)
    stats_out.setdefault("cache_hits", 0)
    stats_out.setdefault("unique_evidence_records", 0)
    stats_out.setdefault("fetch_failures", 0)
    stats_out.setdefault("budget_limit", budget_limit)
    stats_out.setdefault("budget_exhausted", False)
    request_count = 0
    for index, listing_id in enumerate(deduped_ids, 1):
        global_budget = getattr(scraper, "budget", None)
        if global_budget is not None and getattr(global_budget, "exhausted", False):
            stats_out["budget_exhausted"] = True
            break
        if request_count >= budget_limit:
            stats_out["budget_exhausted"] = True
            break
        key = str(listing_id)
        row = by_id.get(key)
        if not row:
            continue
        cached = None if refresh else history_mod.cached_detail(history_db, listing_id, ttl)
        if cached:
            found[key] = cached_detail_payload(cached)
            stats_out["cache_hits"] = int(stats_out.get("cache_hits", 0)) + 1
            continue
        url = row.get("url") or row.get("listing_url") or ""
        if not url:
            continue
        detail = None
        for attempt in range(max_retries + 1):
            if request_count >= budget_limit:
                stats_out["budget_exhausted"] = True
                break
            request_count += 1
            stats_out["network_requests"] = int(
                stats_out.get("network_requests", 0)
            ) + 1
            detail = fetch_listing_detail(url, listing_id, scraper, timeout=timeout)
            if detail.get("status") != "fetch_failed":
                break
            if attempt >= max_retries:
                break
            if delay:
                time.sleep(delay)
        if detail is None:
            continue
        if detail.get("status") != "fetch_failed":
            history_mod.upsert_detail(history_db, detail)
            stats_out["unique_evidence_records"] = int(
                stats_out.get("unique_evidence_records", 0)
            ) + 1
        else:
            stats_out["fetch_failures"] = int(
                stats_out.get("fetch_failures", 0)
            ) + 1
        found[key] = detail
        if index % 25 == 0:
            log.info("Stage 2 detail progress: %s/%s fetched", index, len(listing_ids))
        if delay:
            time.sleep(delay)
        if stats_out.get("budget_exhausted"):
            break
    stats_out["network_requests"] = int(stats_out.get("network_requests", 0))
    stats_out["unique_evidence_records"] = int(
        stats_out.get("unique_evidence_records", 0)
    )
    return found


def select_detail_candidates(
    rows: list[dict[str, Any]], config: Mapping[str, Any],
    *, extra_ids: list[Any] | None = None, max_total: int | None = None,
) -> list[Any]:
    """Choose promising and suspicious listings for stage-2 page inspection.

    Promising allocation is segment-aware: project ranking needs at least the
    configured minimum number of qualified independent sale units in one
    segment, so the budget is distributed across segments with a realistic
    path to that minimum rather than across the highest individual scores
    alone.  The total budget also covers extra IDs, retries and fallback
    attempts; a budget of zero returns no IDs.
    """
    cfg = config.get("verification", {}).get("detail", {})
    max_promising = int(cfg.get("max_promising", 120))
    max_suspicious = int(cfg.get("max_suspicious", 80))
    total_budget = int(cfg.get("max_total_checks", max_promising + max_suspicious))
    if max_total is not None:
        total_budget = min(total_budget, int(max_total))
    if total_budget <= 0:
        return []
    promising_share = float(cfg.get("promising_share", 0.50))
    suspicious_share = float(cfg.get("suspicious_share", 0.30))
    qc_share = float(cfg.get("quality_control_share", 0.20))
    share_total = promising_share + suspicious_share + qc_share
    if share_total > 0:
        promising_limit = max(0, int(round(total_budget * promising_share / share_total)))
        suspicious_limit = max(0, int(round(total_budget * suspicious_share / share_total)))
        promising_limit = min(promising_limit, max_promising)
        suspicious_limit = min(suspicious_limit, max_suspicious)
        qc_limit = max(
            0, total_budget - promising_limit - suspicious_limit
        )
    else:
        promising_limit, suspicious_limit, qc_limit = max_promising, max_suspicious, 0
    eligible = [
        row for row in rows
        if row.get("credibility_eligible") == "yes"
        and row.get("adjusted_score") is not None
        and not row.get("_hard_flags")
    ]
    eligible.sort(key=lambda r: (
        -float(r.get("adjusted_score") or 0),
        str(r.get("listing_id") or ""),
    ))
    min_units = int(
        config.get("project_ranking", {}).get("thresholds", {}).get(
            "min_credible_sale_units", 5
        )
    )
    segment_cap = int(
        cfg.get("segment_max_units", max(min_units + 1, 6))
    )
    strata: dict[str, list[dict[str, Any]]] = {}
    for row in eligible:
        try:
            key = segments.segment_key(row, config)
        except Exception:
            key = str(row.get("canonical_project_id") or row.get("project_name") or "")
        strata.setdefault(key, []).append(row)
    segment_order: list[tuple[tuple[Any, ...], str]] = []
    for key, group in strata.items():
        unique_units = {
            str(row.get("canonical_unit_id") or row.get("listing_id"))
            for row in group
        }
        reachable = 1 if len(unique_units) >= min_units else 0
        mean_score = sum(float(row.get("adjusted_score") or 0) for row in group) / max(len(group), 1)
        evidence_ready = sum(
            1 for row in group
            if row.get("detail_fields_matched")
            or str(row.get("evidence_level") or "") in {"DETAIL_FIELDS_MATCHED", "AGENT_CONFIRMED", "DOCUMENT_CONFIRMED"}
        )
        price_ref_ready = sum(
            1 for row in group
            if str(row.get("price_reference_status") or "").upper() == "SUPPORTED"
        )
        priority = (
            -reachable,
            -min(len(unique_units), min_units + 2),
            -price_ref_ready,
            -evidence_ready,
            -mean_score,
            key,
        )
        segment_order.append((priority, key))
    segment_order.sort()
    promising: list[Any] = []
    promising_ids: set[str] = set()
    # Concentrate the budget on a small number of reachable segments so at
    # least one segment can actually reach the minimum qualified-unit count.
    # Spreading one request per project makes project qualification
    # practically impossible.
    segment_share = float(cfg.get("promising_segment_share", 0.70))
    segment_budget = int(round(promising_limit * max(0.0, min(1.0, segment_share))))
    for _priority, key in segment_order:
        if segment_budget <= 0 or len(promising) >= promising_limit:
            break
        group = strata.get(key) or []
        unique_units = {
            str(row.get("canonical_unit_id") or row.get("listing_id")) for row in group
        }
        if len(unique_units) < min_units:
            continue
        # Prefer the highest-evidence-coverage segment; within it inspect
        # candidates not already confirmed, up to one more than the minimum.
        group.sort(key=lambda row: (
            0 if not row.get("detail_fields_matched") else 1,
            -float(row.get("adjusted_score") or 0),
            str(row.get("listing_id") or ""),
        ))
        taken = 0
        for candidate in group:
            if segment_budget <= 0 or len(promising) >= promising_limit:
                break
            if taken >= segment_cap:
                break
            listing_id = str(candidate.get("listing_id"))
            if listing_id in promising_ids:
                continue
            promising.append(candidate.get("listing_id"))
            promising_ids.add(listing_id)
            taken += 1
            segment_budget -= 1
    # Preserve the individual-opportunity allocation with the remaining
    # promising budget (highest scores, not already selected).
    for candidate in eligible:
        if len(promising) >= promising_limit:
            break
        listing_id = str(candidate.get("listing_id"))
        if listing_id in promising_ids:
            continue
        promising.append(candidate.get("listing_id"))
        promising_ids.add(listing_id)
    suspicious = [
        row for row in rows
        if row.get("credibility_eligible") == "yes"
        and not row.get("_hard_flags")
        and (
            row.get("risk_level") in {"HIGH", "CRITICAL"}
            or row.get("requires_manual_verification") == "yes"
            or bool(row.get("small_sample_review_triggered"))
            or bool(row.get("cluster_review"))
            or str(row.get("price_semantic_status") or "").upper() == "UNRESOLVED"
        )
    ]
    suspicious.sort(key=lambda r: (
        -float(r.get("credibility_score") or 0),
        str(r.get("listing_id") or ""),
    ))
    suspicious_ids = [
        row.get("listing_id") for row in suspicious[:suspicious_limit]
    ]
    selected = list(dict.fromkeys(list(promising) + suspicious_ids))
    selected = selected[:total_budget]
    # Explicit extra IDs still consume the same strict budget.
    for listing_id in extra_ids or []:
        if len(selected) >= total_budget:
            break
        if listing_id is None:
            continue
        if str(listing_id) in {str(item) for item in selected}:
            continue
        selected.append(listing_id)
    # Deterministic stratified quality-control sample.  It is not used to
    # estimate population-wide fraud or active-listing rates.
    if qc_limit > 0:
        selected_ids = {str(item) for item in selected}
        qc_target = min(total_budget, len(selected) + qc_limit)
        strata: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            if str(row.get("listing_id")) in selected_ids:
                continue
            key = str(row.get("canonical_project_id") or row.get("project_name") or "")
            strata.setdefault(key, []).append(row)
        for project in strata:
            strata[project].sort(
                key=lambda row: hashlib.sha256(
                    f"qc|{row.get('listing_id')}|{row.get('canonical_project_id')}".encode(
                        "utf-8"
                    )
                ).hexdigest()
            )
        project_order = sorted(strata)
        index = 0
        while len(selected) < qc_target:
            progressed = False
            for project in project_order:
                group = strata.get(project) or []
                if index < len(group):
                    selected.append(group[index].get("listing_id"))
                    progressed = True
                    if len(selected) >= qc_target:
                        break
            if not progressed:
                break
            index += 1
    return [x for x in selected if x is not None][:total_budget]


def apply_detail_results(
    rows: list[dict[str, Any]], details: Mapping[str, Mapping[str, Any]],
) -> None:
    """Attach detail evidence and explicit field-level states to rows.

    The evaluation is recomputed from retained detail content on every call,
    so restoring an old cached incomplete record cannot preserve a stronger
    evidence level from an earlier implementation.
    """
    for row in rows:
        detail = details.get(str(row.get("listing_id")))
        if not detail:
            continue
        row.setdefault("_original_evidence_level", row.get("evidence_level") or "")
        row["detail_reparsed_from_cached_payload"] = bool(
            detail.get("_recovered_by")
        )
        row["detail_recovery_fields"] = "; ".join(
            detail.get("_recovered_fields") or []
        )
        # imported lazily to avoid a circular import at module load
        import credibility
        credibility._attach_detail(row, detail)
        row["detail_fetched_at"] = detail.get("fetched_at") or ""
        row["detail_status"] = detail.get("status") or ""
        row["detail_http_status"] = detail.get("http_status")
        row["detail_url"] = detail.get("final_url") or detail.get("url") or ""
        row["detail_outcome"] = detail.get("outcome") or _legacy_outcome(detail)
        row["detail_observed_listing_id"] = detail.get("observed_listing_id")
        row["detail_geographic_identity"] = _json(detail.get("geographic_identity") or {})
        row["detail_currency"] = detail.get("currency") or ""
        row["detail_price_semantic_type"] = detail.get("price_semantic_type") or ""
        row["detail_price_semantic_status"] = detail.get("price_semantic_status") or ""
        row["detail_floor_area_sqft"] = detail.get("floor_area_sqft")
        row["detail_floor_area_unit_status"] = detail.get("floor_area_unit_status") or ""
        row["detail_bedrooms_status"] = detail.get("bedrooms_status") or ""
        evaluation = detail_field_evidence(row, detail)
        states = evaluation["fields"]
        mismatches = evaluation["mismatches"]
        missing = evaluation["missing"]
        row["detail_field_states"] = states
        row["detail_field_states_json"] = _json(states)
        row["detail_missing_fields"] = "; ".join(missing)
        row["detail_not_applicable_fields"] = "; ".join(evaluation["not_applicable"])
        row["detail_mismatch_fields"] = "; ".join(
            str(item.get("field")) for item in mismatches
        )
        row["detail_fields_matched"] = bool(evaluation["all_mandatory_matched"])
        row["detail_field_match_reason"] = evaluation.get("reason", "")
        status = str(detail.get("status") or "").lower()
        outcome = row["detail_outcome"]
        # Never leave a stale DETAIL_FIELDS_MATCHED behind after re-evaluation.
        if str(row.get("evidence_level") or "").upper() == "DETAIL_FIELDS_MATCHED":
            row["evidence_level"] = ""
            row["verification_level"] = ""
        if row["detail_fields_matched"]:
            row["evidence_level"] = "DETAIL_FIELDS_MATCHED"
            row["verification_level"] = "DETAIL_FIELDS_MATCHED"
        elif status == "active":
            row["evidence_level"] = "LIVE_PAGE_ONLY"
            row["verification_level"] = "LIVE_PAGE_ONLY"
        else:
            row["evidence_level"] = "SEARCH_CARD_ONLY"
            row["verification_level"] = "SEARCH_CARD_ONLY"
        if outcome == "ACTIVE":
            detail_price = _detail_price_value(detail)
            card_price = _num(row.get("price"))
            if detail_price is not None and card_price is not None and abs(
                detail_price - card_price
            ) > _price_tolerance(card_price):
                row["verification_freshness_status"] = "PRICE_CHANGED"
            else:
                row["verification_freshness_status"] = "ACTIVE"
        elif outcome in {"REMOVED", "REDIRECTED", "WRONG_LISTING_IDENTITY"} or status in {
            "inactive", "removed", "not_found",
        }:
            row["verification_freshness_status"] = "INACTIVE"
        elif outcome == "STATUS_UNKNOWN" or status == "status_unknown":
            row["verification_freshness_status"] = "NOT_CHECKED"
        elif outcome in {"BLOCKED", "PARSER_ERROR", "FETCH_FAILED"} or status == "fetch_failed":
            row["verification_freshness_status"] = "CHECK_FAILED"
        else:
            row["verification_freshness_status"] = "NOT_CHECKED"


def _legacy_outcome(detail: Mapping[str, Any]) -> str:
    status = str(detail.get("status") or "").lower()
    if status == "active":
        return "ACTIVE"
    if status in {"inactive", "removed", "not_found"}:
        return "REMOVED"
    if status == "fetch_failed":
        return "FETCH_FAILED"
    if status == "status_unknown":
        return "STATUS_UNKNOWN"
    return ""


def _price_tolerance(price: float, config: Mapping[str, Any] | None = None) -> float:
    dq = (config or {}).get("data_quality", {}) if config else {}
    pct = float(dq.get("price_disagreement_pct", 1.0))
    minimum = float(dq.get("price_disagreement_min_rm", 1000.0))
    return max(minimum, pct / 100.0 * abs(price))


def _detail_price_value(detail: Mapping[str, Any]) -> float | None:
    price_details = detail.get("price_details")
    if isinstance(price_details, Mapping):
        value = _num(price_details.get("price"))
        if value is not None:
            return value
    # Legacy cached rows only have the scalar field.  This is used for the
    # freshness comparison, never as field-level semantics evidence.
    return _num(detail.get("price"))


def _area_tolerance(area: float) -> float:
    return max(10.0, area * 0.02)


def _bedroom_evidence(detail: Mapping[str, Any]) -> tuple[int | None, str]:
    raw = detail.get("bedrooms")
    status = str(detail.get("bedrooms_status") or "").lower()
    if raw in (None, ""):
        return None, status or "unknown"
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None, "invalid"
    if not math.isfinite(value) or not value.is_integer() or value < 0:
        return None, "non_integral"
    return int(value), status or ("studio" if value == 0 else "known")


def _field_state(
    field: str, state: str, **extra: Any,
) -> dict[str, Any]:
    item = {"state": state}
    item.update({key: value for key, value in extra.items() if value not in (None, "")})
    return item


def detail_field_evidence(
    row: Mapping[str, Any], detail: Mapping[str, Any],
) -> dict[str, Any]:
    """Return explicit per-field evidence states for one retained detail page.

    A field is only MATCHED with positive retained evidence.  Absence of a
    mismatch is never a match.  Detail geographic identity is taken only from
    the detail page and is never constructed by copying the search card.
    """
    states: dict[str, dict[str, Any]] = {}
    listing_id = row.get("listing_id")
    requested_id = detail.get("requested_listing_id", listing_id)
    observed_id = detail.get("observed_listing_id")
    if observed_id in (None, ""):
        states["observed_listing_id"] = _field_state(
            "observed_listing_id", FIELD_MISSING,
            reason="detail_page_has_no_observed_listing_id",
        )
    elif str(observed_id) != str(listing_id) or str(observed_id) != str(requested_id):
        states["observed_listing_id"] = _field_state(
            "observed_listing_id", FIELD_MISMATCHED,
            card=listing_id, detail=observed_id,
        )
    else:
        states["observed_listing_id"] = _field_state(
            "observed_listing_id", FIELD_MATCHED,
            card=listing_id, detail=observed_id,
        )

    detail_status = str(detail.get("status") or "").lower()
    outcome = str(detail.get("outcome") or _legacy_outcome(detail) or "").upper()
    if outcome == "ACTIVE" and detail_status == "active":
        states["detail_status"] = _field_state(
            "detail_status", FIELD_MATCHED, detail="ACTIVE",
        )
    elif detail_status == "status_unknown" or outcome == "STATUS_UNKNOWN":
        states["detail_status"] = _field_state(
            "detail_status", FIELD_MISSING, reason="status_code_missing",
        )
    elif detail_status in {"active"}:
        states["detail_status"] = _field_state(
            "detail_status", FIELD_MISSING, reason="active_status_not_explicitly_confirmed",
        )
    else:
        states["detail_status"] = _field_state(
            "detail_status", FIELD_MISMATCHED, detail=detail_status or outcome,
        )

    # Project identity: compare the retained detail name with the card project.
    detail_name = str(detail.get("property_name") or detail.get("title") or "").strip()
    card_project = str(row.get("project_name") or "").strip()
    if not detail_name or not card_project:
        states["canonical_project_identity"] = _field_state(
            "canonical_project_identity", FIELD_MISSING,
            reason="detail_or_card_project_name_missing",
        )
    else:
        import identity
        card_state = str(row.get("geographic_state") or row.get("state") or "")
        detail_state_geo = str(detail.get("region_text") or "")
        card_canonical = identity.canonical_project_id(card_project, card_state)
        detail_canonical = (
            identity.canonical_project_id(detail_name, detail_state_geo)
            if detail_state_geo else ""
        )
        if (
            pgb.project_matches(detail_name, card_project)
            or (detail_canonical and card_canonical == detail_canonical)
        ):
            states["canonical_project_identity"] = _field_state(
                "canonical_project_identity", FIELD_MATCHED,
                card=card_project, detail=detail_name,
            )
        else:
            states["canonical_project_identity"] = _field_state(
                "canonical_project_identity", FIELD_MISMATCHED,
                card=card_project, detail=detail_name,
            )

    # Geographic identity comes ONLY from the detail page.
    detail_region = str(detail.get("region_text") or "").strip()
    card_state = str(row.get("state") or "").strip()
    if not detail_region:
        states["geographic_identity"] = _field_state(
            "geographic_identity", FIELD_MISSING,
            reason="detail_page_geography_missing",
        )
    elif not card_state:
        states["geographic_identity"] = _field_state(
            "geographic_identity", FIELD_MISSING,
            reason="card_state_missing",
        )
    elif pgb.normalize_state(detail_region) != pgb.normalize_state(card_state):
        states["geographic_identity"] = _field_state(
            "geographic_identity", FIELD_MISMATCHED,
            card=card_state, detail=detail_region,
        )
    else:
        states["geographic_identity"] = _field_state(
            "geographic_identity", FIELD_MATCHED,
            card=card_state, detail=detail_region,
        )

    listing_type = str(detail.get("listing_type") or "").upper()
    if not listing_type or not str(detail.get("transaction_kind") or ""):
        if not listing_type:
            states["transaction_type"] = _field_state(
                "transaction_type", FIELD_MISSING, reason="detail_listing_type_missing",
            )
        else:
            states["transaction_type"] = _field_state(
                "transaction_type", FIELD_MISMATCHED, detail=listing_type,
            )
    elif listing_type in {"SALE", "NEW"}:
        states["transaction_type"] = _field_state(
            "transaction_type", FIELD_MATCHED, detail=listing_type,
        )
    elif listing_type in {"RENT", "RENTAL"}:
        states["transaction_type"] = _field_state(
            "transaction_type", FIELD_MISMATCHED, detail=listing_type,
        )
    else:
        states["transaction_type"] = _field_state(
            "transaction_type", FIELD_MISMATCHED, detail=listing_type,
        )

    detail_price = _detail_price_value(detail)
    semantic_type = str(detail.get("price_semantic_type") or "").upper()
    semantic_status = str(detail.get("price_semantic_status") or "").upper()
    if detail_price is None:
        states["whole_unit_price_semantics"] = _field_state(
            "whole_unit_price_semantics", FIELD_MISSING, reason="detail_price_missing",
        )
    elif semantic_type == price_sem.WHOLE_UNIT_ASK and semantic_status == price_sem.SUPPORTED:
        states["whole_unit_price_semantics"] = _field_state(
            "whole_unit_price_semantics", FIELD_MATCHED, detail=semantic_type,
        )
    else:
        states["whole_unit_price_semantics"] = _field_state(
            "whole_unit_price_semantics", FIELD_MISMATCHED,
            detail=semantic_type or semantic_status or "unknown",
        )

    detail_currency = str(detail.get("currency") or "").upper()
    if not detail_currency:
        states["currency"] = _field_state(
            "currency", FIELD_MISSING, reason="detail_currency_missing",
        )
    elif detail_currency != price_sem.DEFAULT_CURRENCY:
        states["currency"] = _field_state(
            "currency", FIELD_MISMATCHED, detail=detail_currency,
        )
    else:
        states["currency"] = _field_state(
            "currency", FIELD_MATCHED, detail=detail_currency,
        )

    card_price = _num(row.get("price"))
    if detail_price is None:
        states["price"] = _field_state("price", FIELD_MISSING, reason="detail_price_missing")
    elif card_price is None:
        states["price"] = _field_state("price", FIELD_MISSING, reason="card_price_missing")
    elif abs(detail_price - card_price) > _price_tolerance(card_price):
        states["price"] = _field_state(
            "price", FIELD_MISMATCHED, card=card_price, detail=detail_price,
        )
    else:
        states["price"] = _field_state(
            "price", FIELD_MATCHED, card=card_price, detail=detail_price,
        )

    detail_area = _num(detail.get("floor_area_sqft"))
    area_unit_status = str(detail.get("floor_area_unit_status") or "").lower()
    card_area = _num(row.get("area_sqft"))
    if area_unit_status in {"sqft", "sqm_converted"}:
        states["area_unit"] = _field_state(
            "area_unit", FIELD_MATCHED, detail=area_unit_status,
        )
    elif area_unit_status in {"invalid", "conflict"}:
        states["area_unit"] = _field_state(
            "area_unit", FIELD_MISMATCHED, detail=area_unit_status,
        )
    else:
        states["area_unit"] = _field_state(
            "area_unit", FIELD_MISSING, reason="detail_area_unit_unvalidated",
        )
    if detail_area is None or detail_area <= 0:
        states["floor_area"] = _field_state(
            "floor_area", FIELD_MISSING, reason="detail_floor_area_missing_or_unvalidated",
        )
    elif card_area is None or card_area <= 0:
        states["floor_area"] = _field_state(
            "floor_area", FIELD_MISSING, reason="card_floor_area_missing",
        )
    elif abs(detail_area - card_area) > _area_tolerance(card_area):
        states["floor_area"] = _field_state(
            "floor_area", FIELD_MISMATCHED, card=card_area, detail=detail_area,
        )
    else:
        states["floor_area"] = _field_state(
            "floor_area", FIELD_MATCHED, card=card_area, detail=detail_area,
        )

    detail_bedrooms, detail_bedroom_status = _bedroom_evidence(detail)
    card_bedrooms = _num(row.get("bedrooms"))
    card_bedroom_status = str(row.get("bedrooms_status") or "").lower()
    card_bedroom_integral = (
        card_bedrooms is not None
        and math.isfinite(card_bedrooms)
        and float(card_bedrooms).is_integer()
        and card_bedrooms >= 0
    )
    if detail_bedrooms is None or detail_bedroom_status in {"non_integral", "invalid"}:
        if detail_bedroom_status in {"non_integral", "invalid"}:
            states["bedrooms"] = _field_state(
                "bedrooms", FIELD_MISMATCHED, detail=detail.get("bedrooms"),
            )
        else:
            states["bedrooms"] = _field_state(
                "bedrooms", FIELD_MISSING, reason="detail_bedrooms_missing",
            )
    elif not card_bedroom_integral:
        states["bedrooms"] = _field_state(
            "bedrooms", FIELD_MISMATCHED if card_bedroom_status == "non_integral" else FIELD_MISSING,
            card=row.get("bedrooms"),
        )
    elif int(card_bedrooms) != detail_bedrooms:
        states["bedrooms"] = _field_state(
            "bedrooms", FIELD_MISMATCHED,
            card=card_bedrooms, detail=detail_bedrooms,
        )
    else:
        states["bedrooms"] = _field_state(
            "bedrooms", FIELD_MATCHED,
            card=card_bedrooms, detail=detail_bedrooms,
        )

    card_layout = str(row.get("layout_type") or "").strip().lower()
    detail_layout = str(detail.get("detailed_layout_type") or "").strip().lower()
    layout_relevant = bool(
        card_layout in {"duplex", "dual_key", "penthouse", "soho", "studio"}
        or detail_layout in {"duplex", "dual_key", "penthouse", "soho", "studio"}
    )
    if not layout_relevant:
        states["layout_unit_type"] = _field_state(
            "layout_unit_type", FIELD_NOT_APPLICABLE,
        )
    elif not detail_layout:
        states["layout_unit_type"] = _field_state(
            "layout_unit_type", FIELD_MISSING, reason="detail_layout_type_missing",
        )
    elif card_layout and card_layout != "standard" and detail_layout != card_layout:
        states["layout_unit_type"] = _field_state(
            "layout_unit_type", FIELD_MISMATCHED,
            card=card_layout, detail=detail_layout,
        )
    elif card_layout == "standard" and detail_layout in {
        "duplex", "dual_key", "penthouse", "soho",
    }:
        states["layout_unit_type"] = _field_state(
            "layout_unit_type", FIELD_MISMATCHED,
            card=card_layout, detail=detail_layout,
        )
    else:
        states["layout_unit_type"] = _field_state(
            "layout_unit_type", FIELD_MATCHED,
            card=card_layout or "standard", detail=detail_layout,
        )

    mismatches = [
        {"field": field, **{k: v for k, v in item.items() if k != "state"}}
        for field, item in states.items()
        if item.get("state") == FIELD_MISMATCHED
    ]
    missing = [
        field for field, item in states.items()
        if item.get("state") == FIELD_MISSING and field in DETAIL_MANDATORY_FIELDS
    ]
    not_applicable = [
        field for field, item in states.items()
        if item.get("state") == FIELD_NOT_APPLICABLE
    ]
    all_matched = all(
        states.get(field, {}).get("state") in {FIELD_MATCHED, FIELD_NOT_APPLICABLE}
        for field in DETAIL_MANDATORY_FIELDS
    ) and not any(
        item.get("state") == FIELD_MISMATCHED for item in states.values()
    )
    reason = ""
    if not all_matched:
        failed = [
            f"{field}:{states.get(field, {}).get('state', 'MISSING')}"
            for field in DETAIL_MANDATORY_FIELDS
            if states.get(field, {}).get("state") not in {FIELD_MATCHED, FIELD_NOT_APPLICABLE}
        ]
        reason = "incomplete_or_mismatched_detail_evidence:" + ",".join(failed)
    return {
        "fields": states,
        "mismatches": mismatches,
        "missing": missing,
        "not_applicable": not_applicable,
        "all_mandatory_matched": all_matched,
        "reason": reason,
    }


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def detail_field_mismatches(
    row: Mapping[str, Any], detail: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Return only explicit MISMATCHED detail fields (never missing ones).

    Callers that need field-level completeness must use
    :func:`detail_field_evidence`; an empty mismatch list is not evidence
    that mandatory attributes were present.
    """
    evaluation = detail_field_evidence(row, detail)
    return evaluation["mismatches"]


def validate_price_correction(
    row: Mapping[str, Any],
    result: Mapping[str, Any],
    detail: Mapping[str, Any] | None,
    config: Mapping[str, Any],
) -> tuple[bool, str]:
    """Allow an AI correction only when retained source content confirms it.

    A URL plus an AI ``REAL`` label/confidence is not evidence.  The corrected
    whole-unit price must be present on the same listing's retained detail
    page with matching identity and sale semantics.
    """
    ai_cfg = config.get("verification", {}).get("ai", {})
    if not bool(ai_cfg.get("auto_apply_corrected_price", False)):
        return False, "auto_apply_disabled"
    proposed = _num(result.get("corrected_price_if_supported"))
    if proposed is None or proposed <= 0:
        return False, "no_proposed_price"
    if str(result.get("classification") or "").upper() != "REAL":
        return False, "classification_not_real"
    if float(result.get("confidence") or 0) < float(
        ai_cfg.get("corrected_price_min_confidence", 0.85)
    ):
        return False, "confidence_below_threshold"
    if not detail or str(detail.get("status") or "").lower() != "active":
        return False, "no_active_detail_evidence"
    if str(detail.get("outcome") or _legacy_outcome(detail)) != "ACTIVE":
        return False, "detail_status_not_explicitly_active"
    validation_row = dict(row)
    validation_row["price"] = proposed
    evaluation = detail_field_evidence(validation_row, detail)
    if not evaluation["all_mandatory_matched"]:
        states = evaluation["fields"]
        failed = [
            f"{field}:{states.get(field, {}).get('state', 'MISSING')}"
            for field in DETAIL_MANDATORY_FIELDS
            if states.get(field, {}).get("state") not in {FIELD_MATCHED, FIELD_NOT_APPLICABLE}
        ]
        return False, "detail_identity_or_semantics_incomplete:" + ",".join(failed)
    detail_price = _detail_price_value(detail)
    if detail_price is None or abs(detail_price - proposed) > max(
        1000.0, proposed * 0.01
    ):
        return False, "proposed_price_not_confirmed_by_detail"
    if str(detail.get("listing_type") or "").upper() not in {"SALE", "NEW"}:
        return False, "detail_not_sale"
    return True, "detail_fields_match_and_price_confirmed"


def upgrade_legacy_cached_detail(
    detail: Mapping[str, Any],
) -> dict[str, Any]:
    """Reparse an older cached detail payload with current validated fields.

    The original detail-page extraction predates the v3.1.1 field-level
    evidence schema.  Its ``payload_json`` still carries the original page
    facts (listing id, price text and price type, floor-area text, bedroom
    count, listing type, region).  This adapter reuses the *current*
    validated price/area/bedroom parsers on those retained facts and never
    copies a value from the search card.  Original timestamps, content hashes
    and raw fields are preserved.  A payload that already has the current
    schema is returned unchanged.
    """
    out = dict(detail)
    if out.get("observed_listing_id") not in (None, ""):
        return out
    listing_id = out.get("listing_id")
    if listing_id in (None, ""):
        return out
    out["observed_listing_id"] = listing_id
    out.setdefault("requested_listing_id", listing_id)
    out["_recovered_by"] = "v3.1.2_cached_detail_reparse"
    recovered: list[str] = []

    # Price: feed the retained detail-page price fields to the current sale
    # price parser.  No search-card value is used here.
    listing_data = {
        "id": listing_id,
        "price": out.get("price"),
        "pricePretty": out.get("price_pretty") or out.get("pricePretty"),
        "listingType": out.get("listing_type"),
        "typeCode": out.get("listing_type"),
        "additionalData": {
            "priceType": out.get("price_type") or "",
            "regionText": out.get("region_text") or "",
        },
    }
    try:
        price_details = pgb.parse_price_details(
            {"listingData": listing_data}, listing_purpose="sale",
            observed_at=out.get("fetched_at"),
        )
    except Exception:
        price_details = {}
    if price_details:
        out["price_details"] = price_details
        for field, source in (
            ("currency", "currency"),
            ("payment_frequency", "payment_frequency"),
            ("price_semantic_type", "price_semantic_type"),
            ("price_semantic_status", "price_semantic_status"),
            ("price_parser_reasons", "price_parser_reasons"),
        ):
            if price_details.get(source) not in (None, ""):
                out[field] = price_details[source]
                recovered.append(field)
    listing_type = str(out.get("listing_type") or "").upper()
    if listing_type in {"SALE", "NEW"}:
        out["transaction_kind"] = "sale"
        recovered.append("transaction_kind")
    elif listing_type in {"RENT", "RENTAL"}:
        out["transaction_kind"] = "rent"
        recovered.append("transaction_kind")

    # Floor area: only accept an explicitly unit-bearing text retained in the
    # detail payload (metatable, amenities or listing features).  The
    # structured numeric floor_area alone is not enough to assert sqft.
    details_obj: dict[str, Any] = {}
    try:
        parsed_details = json.loads(str(out.get("details_json") or "{}"))
        if isinstance(parsed_details, Mapping):
            details_obj = dict(parsed_details)
    except (TypeError, ValueError):
        details_obj = {}

    texts: list[str] = []
    for item in details_obj.get("details") or []:
        if isinstance(item, Mapping):
            texts.append(str(item.get("value") or item.get("text") or ""))
        else:
            texts.append(str(item))
    for container in (
        (details_obj.get("detailsData") or {}).get("metatable", {}) or {},
        details_obj.get("propertyOverview") or {},
    ):
        items = container.get("items") if isinstance(container, Mapping) else None
        if isinstance(items, list):
            texts.extend(
                str(item.get("value") or item.get("text") or "")
                for item in items if isinstance(item, Mapping)
            )
    try:
        amenities = (
            ((details_obj.get("propertyOverview") or {}).get("propertyInfo") or {})
            .get("amenities") or []
        )
    except AttributeError:
        amenities = []
    for amenity in amenities:
        if isinstance(amenity, Mapping) and str(amenity.get("unit") or "").lower().startswith("sq"):
            texts.append(f"{amenity.get('value')} {amenity.get('unit')}")
    # Legacy payload shape has a flat details list and the nested overview.
    for item in details_obj.get("listingFeatures") or []:
        if isinstance(item, Mapping):
            texts.append(str(item.get("text") or item.get("value") or ""))

    area_candidates: list[dict[str, Any]] = []
    for text in texts:
        if not re.search(r"(?i)floor\s*area|\bsq\.?\s*ft\b|\bsq\.?\s*m\b|\bSQFT\b", text):
            continue
        try:
            parsed = pgb.parse_area_text(text)
        except Exception:
            continue
        if parsed.get("area_sqft") is not None:
            area_candidates.append(parsed)
    if area_candidates:
        raw_area = out.get("floor_area")
        try:
            raw_number = float(raw_area) if raw_area not in (None, "") else None
        except (TypeError, ValueError):
            raw_number = None
        chosen = area_candidates[0]
        if raw_number is not None:
            for candidate in area_candidates:
                try:
                    source_value = float(candidate.get("area_source_value") or 0)
                except (TypeError, ValueError):
                    continue
                if abs(source_value - raw_number) <= max(1.0, raw_number * 0.02):
                    chosen = candidate
                    break
        out["floor_area_sqft"] = chosen.get("area_sqft")
        out["floor_area_unit_status"] = chosen.get("area_unit_status") or "unknown"
        out["floor_area_source_value"] = chosen.get("area_source_value")
        out["floor_area_source_unit"] = chosen.get("area_source_unit") or ""
        recovered.extend(("floor_area_sqft", "floor_area_unit_status"))

    bedrooms = out.get("bedrooms")
    if bedrooms not in (None, ""):
        try:
            number = float(bedrooms)
            if math.isfinite(number) and number.is_integer() and number >= 0:
                out["bedrooms_status"] = "studio" if number == 0 else "known"
                recovered.append("bedrooms_status")
            else:
                out["bedrooms_status"] = "non_integral"
        except (TypeError, ValueError):
            pass
    layout_text = " ".join(str(out.get(k) or "") for k in ("title", "description")).lower()
    if not out.get("detailed_layout_type"):
        for token, label in (
            ("dual key", "dual_key"), ("dual-key", "dual_key"),
            ("duplex", "duplex"), ("penthouse", "penthouse"), ("soho", "soho"),
        ):
            if token in layout_text:
                out["detailed_layout_type"] = label
                recovered.append("detailed_layout_type")
                break
    property_text = " ".join(texts).lower()
    if not out.get("property_type"):
        for label in ("service residence", "serviced residence", "serviced apartment",
                      "condominium", "condo", "apartment", "flat"):
            if label in property_text:
                out["property_type"] = label.title()
                recovered.append("property_type")
                break
    out["_recovered_fields"] = sorted(set(recovered))
    return out


def restore_cached_details(
    rows: list[dict[str, Any]], history_db: str, config: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Restore only fresh cached detail evidence for an offline rescore.

    Original timestamps are preserved.  Expired cache rows stay in the
    history database for audit but are not attached and cannot qualify a
    current ranking.
    """
    detail_cfg = config.get("verification", {}).get("detail", {})
    ttl = int(detail_cfg.get("cache_ttl_days", 14))
    restored: dict[str, dict[str, Any]] = {}
    for row in rows:
        listing_id = row.get("listing_id")
        if listing_id is None:
            continue
        cached = history_mod.cached_detail(history_db, listing_id, ttl)
        if cached:
            restored[str(listing_id)] = upgrade_legacy_cached_detail(
                cached_detail_payload(cached)
            )
    if restored:
        apply_detail_results(rows, restored)
    return restored


def apply_ai_result(row: dict[str, Any], result: Mapping[str, Any], config: Mapping[str, Any]) -> None:
    """Merge an AI response into a row without treating AI as ground truth."""
    cfg = config.get("verification", {}).get("ai", {})
    meta = result.get("_meta") or {}
    row["ai_called"] = "yes" if (meta.get("called") or meta.get("cache")) else "no"
    row["ai_cache_hit"] = "yes" if meta.get("cache") else "no"
    row["ai_model"] = meta.get("model") or cfg.get("model", "")
    row["ai_classification"] = result.get("classification") or ""
    row["ai_confidence"] = result.get("confidence")
    row["ai_red_flags"] = "; ".join(result.get("detected_red_flags") or [])
    row["ai_evidence"] = "; ".join(result.get("evidence") or [])
    row["ai_corrected_price"] = result.get("corrected_price_if_supported")
    row["ai_source_urls"] = " | ".join(result.get("source_urls") or [])
    row["ai_recommended_action"] = result.get("recommended_action") or ""
    row["ai_error"] = result.get("error") or ""
    proposed = result.get("corrected_price_if_supported")
    if proposed not in (None, ""):
        row["proposed_price"] = proposed
        row["proposed_price_source"] = "deepseek_proposal"
        row["proposed_price_status"] = "AI_PROPOSED_UNVERIFIED"
        row["proposed_price_evidence"] = json.dumps({
            "classification": result.get("classification"),
            "confidence": result.get("confidence"),
            "evidence": result.get("evidence") or [],
            "source_urls": result.get("source_urls") or [],
            "note": (
                "AI proposal only. Not used as effective price until retained "
                "source content independently confirms the same listing/unit "
                "identity and whole-unit price semantics."
            ),
        }, ensure_ascii=False, separators=(",", ":"))
    if result.get("error"):
        return
    classification = str(result.get("classification") or "").upper()
    confidence = float(result.get("confidence") or 0)
    min_confidence = float(cfg.get("classification_real_min_confidence", 0.8))
    flag_confidence = float(cfg.get("classification_flag_min_confidence", 0.70))
    row["verification_source"] = "deepseek+deterministic"
    if classification == "REAL":
        if confidence >= min_confidence and result.get("source_urls") and result.get("evidence"):
            row["verification_status"] = "AI_REVIEWED_REAL"
        else:
            row["verification_status"] = "MANUAL_REVIEW_REQUIRED"
            row["requires_manual_verification"] = "yes"
    elif classification in {"UNVERIFIED", "INSUFFICIENT_DATA"}:
        row["verification_status"] = "MANUAL_REVIEW_REQUIRED"
        row["requires_manual_verification"] = "yes"
    elif confidence >= flag_confidence and result.get("evidence"):
        row["verification_status"] = "AI_FLAGGED"
        row["requires_manual_verification"] = "yes"
    else:
        row["verification_status"] = "MANUAL_REVIEW_REQUIRED"
        row["requires_manual_verification"] = "yes"
    row["verification_checked_at"] = _utc_now()


def select_ai_candidates(
    rows: list[dict[str, Any]], config: Mapping[str, Any],
    *, max_candidates: int | None = None,
) -> list[dict[str, Any]]:
    """Select ambiguous, financially attractive candidates for AI review."""
    ai_cfg = config.get("verification", {}).get("ai", {})
    min_score = float(ai_cfg.get("min_revised_score", 55))
    risk_levels = {str(x).upper() for x in ai_cfg.get("ambiguous_risk_levels", [])}
    out = []
    for row in rows:
        if row.get("credibility_eligible") != "yes":
            continue
        if row.get("risk_level") not in risk_levels:
            continue
        if float(row.get("revised_investment_score") or 0) < min_score:
            continue
        if row.get("requires_manual_verification") != "yes":
            continue
        out.append(row)
    out.sort(key=lambda r: float(r.get("adjusted_score") or 0), reverse=True)
    if max_candidates is not None:
        out = out[:max_candidates]
    return out


__all__ = [
    "extract_listing_detail",
    "fetch_listing_detail",
    "fetch_details",
    "details_by_listing",
    "select_detail_candidates",
    "apply_detail_results",
    "detail_field_mismatches",
    "validate_price_correction",
    "upgrade_legacy_cached_detail",
    "restore_cached_details",
    "AICallBudget",
    "DeepSeekClient",
    "WebSearchClient",
    "apply_ai_result",
    "select_ai_candidates",
]
