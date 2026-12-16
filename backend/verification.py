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

log = logging.getLogger(__name__)

ALLOWED_AI_CLASSIFICATIONS = {
    "REAL", "UNVERIFIED", "LIKELY_FAKE", "LELONG",
    "ROOM_OR_PARTIAL", "MISREPRESENTED", "INSUFFICIENT_DATA",
}
AI_PROMPT_VERSION_FALLBACK = "v3.0"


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
    """Parse a listing detail page into retained structured evidence."""
    fetched_at = fetched_at or _utc_now()
    content_hash = hashlib.sha256((html or "").encode("utf-8", errors="ignore")).hexdigest()
    base: dict[str, Any] = {
        "listing_id": listing_id,
        "url": url,
        "final_url": final_url,
        "http_status": http_status,
        "fetched_at": fetched_at,
        "status": "fetch_failed",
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
        "property_name": "",
        "floor_area": None,
        "bedrooms": None,
        "bathrooms": None,
        "price": None,
        "listing_type": "",
        "studio_or_room_text": "",
        "agent_agency": "",
        "agent_license": "",
        "agent_verified": None,
    }
    if http_status != 200:
        base["status"] = "inactive" if http_status in {404, 410} else "fetch_failed"
        return base
    page_data, _ = pgb.extract_page_payload(html)
    if not page_data:
        base["status"] = "inactive"
        return base
    data = page_data.get("data", {}) or {}
    listing = data.get("listingData") or {}
    if not listing:
        base["status"] = "inactive"  # redirect to project/search page
        return base
    live_id = listing.get("listingId")
    if str(live_id) != str(listing_id):
        base["status"] = "inactive"
        return base
    if str(listing.get("statusCode") or "ACT").upper() != "ACT":
        base["status"] = "inactive"
        return base
    if "/property-listing/" not in str(final_url or "") and "/property-for-sale/" in str(final_url or ""):
        base["status"] = "inactive"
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

    base.update({
        "status": "active",
        "title": listing.get("propertyName") or listing.get("localizedTitle") or description_title,
        "headline": headline,
        "description": description,
        "badges": badges if isinstance(badges, list) else _json(badges),
        "features": features,
        "details_json": details_json,
        "agent": agent,
        "price_data": price_data,
        "property_name": listing.get("propertyName") or "",
        "floor_area": listing.get("floorArea"),
        "bedrooms": listing.get("bedrooms"),
        "bathrooms": listing.get("bathrooms"),
        "price": price,
        "price_pretty": price_pretty,
        "price_type": price_type,
        "listing_type": listing.get("listingType") or "",
        "studio_or_room_text": listing.get("studioOrRoomText") or "",
        "tenure": listing.get("tenure") or "",
        "region_text": listing.get("regionText") or "",
        "district_text": listing.get("districtText") or "",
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
) -> dict[str, Any]:
    """Fetch/cache detail pages for selected IDs; returns {listing_id: detail}."""
    detail_cfg = config.get("verification", {}).get("detail", {})
    ttl = int(detail_cfg.get("cache_ttl_days", 30))
    timeout = int(detail_cfg.get("timeout_seconds", 30))
    delay = float(detail_cfg.get("request_delay_seconds", 0.5))
    refresh = bool(detail_cfg.get("refresh_cache", False))
    by_id = {str(row.get("listing_id")): row for row in rows}
    found: dict[str, dict[str, Any]] = {}
    for index, listing_id in enumerate(listing_ids, 1):
        key = str(listing_id)
        row = by_id.get(key)
        if not row:
            continue
        cached = None if refresh else history_mod.cached_detail(history_db, listing_id, ttl)
        if cached:
            found[key] = cached_detail_payload(cached)
            continue
        url = row.get("url") or row.get("listing_url") or ""
        if not url:
            continue
        detail = fetch_listing_detail(url, listing_id, scraper, timeout=timeout)
        if detail.get("status") != "fetch_failed":
            history_mod.upsert_detail(history_db, detail)
        found[key] = detail
        if index % 25 == 0:
            log.info("Stage 2 detail progress: %s/%s fetched", index, len(listing_ids))
        if delay:
            time.sleep(delay)
    return found


def select_detail_candidates(
    rows: list[dict[str, Any]], config: Mapping[str, Any],
    *, extra_ids: list[Any] | None = None,
) -> list[Any]:
    """Choose promising and suspicious listings for stage-2 page inspection."""
    cfg = config.get("verification", {}).get("detail", {})
    max_promising = int(cfg.get("max_promising", 120))
    max_suspicious = int(cfg.get("max_suspicious", 80))
    eligible = [
        row for row in rows
        if row.get("credibility_eligible") == "yes"
        and row.get("adjusted_score") is not None
    ]
    eligible.sort(key=lambda r: float(r.get("adjusted_score") or 0), reverse=True)
    promising = [row.get("listing_id") for row in eligible[:max_promising]]
    suspicious = [
        row for row in rows
        if row.get("credibility_eligible") != "yes"
        or row.get("risk_level") in {"HIGH", "CRITICAL"}
        or row.get("requires_manual_verification") == "yes"
    ]
    suspicious.sort(key=lambda r: (
        0 if r.get("credibility_eligible") != "yes" else 1,
        -float(r.get("credibility_score") or 0),
    ))
    selected = list(dict.fromkeys(
        list(promising) + [row.get("listing_id") for row in suspicious[:max_suspicious]]
        + list(extra_ids or [])
    ))
    return [x for x in selected if x is not None]


def apply_detail_results(
    rows: list[dict[str, Any]], details: Mapping[str, Mapping[str, Any]],
) -> None:
    """Attach detail evidence and live-status fields to scoring rows."""
    for row in rows:
        detail = details.get(str(row.get("listing_id")))
        if not detail:
            continue
        # imported lazily to avoid a circular import at module load
        import credibility
        credibility._attach_detail(row, detail)
        row["detail_fetched_at"] = detail.get("fetched_at") or ""
        row["detail_status"] = detail.get("status") or ""
        row["detail_http_status"] = detail.get("http_status")
        row["detail_url"] = detail.get("final_url") or detail.get("url") or ""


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
    "AICallBudget",
    "DeepSeekClient",
    "WebSearchClient",
    "apply_ai_result",
    "select_ai_candidates",
]
