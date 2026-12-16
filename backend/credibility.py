#!/usr/bin/env python3
"""Deterministic listing-credibility and fraud-risk signals (v3).

This is a heuristic risk engine, not a fraud probability model. It applies
deterministic checks to every listing, then a separate opt-in stage can fetch
detail pages and use DeepSeek for a small ambiguous set.

Key principles:
* generic marketing ("below market", "urgent sale", "not auction") is not
  treated as confirmed fraud;
* price anomalies are penalised but do not by themselves make a listing
  ineligible (genuine below-market deals must remain discoverable);
* only confirmed auction/invalid/inactive/room/materially misrepresented
  listings are hard-excluded from the default shortlist;
* comparable evidence requires >=5 credible units, and each unit counts once.
"""

from __future__ import annotations

import json
import math
import re
import statistics
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

import identity
import pg_common as pgb

# ---------------------------------------------------------------------------
# Pattern sets. Kept explicit so English, Malay and Chinese terms are covered.
# ---------------------------------------------------------------------------

_STRONG_AUCTION = re.compile(
    r"(?i)(?:"
    r"\bbank\s+auction\b|\bbank\s+lelong\b|\blelongan\b|\bforeclos(?:ure|ed)\b|"
    r"\bcourt\s+auction\b|\breserve\s+price\b|\bharga\s+simpanan\b|"
    r"\bpower\s+of\s+sale\b|\bjual\s+lelong\b|\brumah\s+lelong\b|"
    r"\bmenghadapi\s+lelong\b|\bdirebut\s+balik\b|\bauction(?:ed)?\b|"
    r"\blelong\b(?!\s*(?:price|harga))|"
    r"拍卖|法拍|法院拍卖|银行拍卖|断供|司法拍卖|拍卖房|法拍屋|竞拍|竞标|保留价"
    r")"
)
_WEAK_AUCTION = re.compile(
    r"(?i)(?:\blelong\s+(?:price|harga|rate)\b|\bauction\s+(?:price|rate)\b|"
    r"\btender\s+price\b|\bharga\s+tender\b|\bbidding\s+price\b)"
)
_NEGATION = re.compile(
    r"(?i)(?:\b(?:not|no|non|without|isn't|isnt|bukan|tidak|tiada|bebas)\b|"
    r"不是|非|无|没有|不)")
_ROOM_OR_PARTIAL = re.compile(
    r"(?i)(?:"
    r"\broom\s+(?:for\s+sale|for\s+rent|rental|only)\b|"
    r"\bsingle\s+room\b|\bmaster\s+room\b|\bmiddle\s+room\b|\bsmall\s+room\b|"
    r"\bbilik\s+(?:sewa|untuk\s+disewa|kosong|sewa)\b|\bsewa\s+bilik\b|"
    r"\bpartial\s+ownership\b|\bpart\s+ownership\b|\bhalf\s+share\b|"
    r"\bshared\s+ownership\b|\bfractional\s+ownership\b|\btimeshare\b|"
    r"\btime\s+share\b|\bcar\s*park\s+(?:only|for\s+sale)\b|"
    r"\bparking\s+(?:only|bay\s+for\s+sale)\b|\baccessory\s+lot\b|"
    r"\bstorage\s+only\b|"
    r"房间出租|房间出售|单间出租|单间出售|分租|合租|部分产权|半份产权|"
    r"车位出售|车位出租|分时度假|储物间"
    r")"
)
_BAIT_PRICE = re.compile(
    r"(?i)(?:"
    r"\bbooking\s+fee\b|\bbooking\s+deposit\b|\breservation\s+fee\b|"
    r"\bdown\s*payment\b|\bdownpayment\b|\bdeposit\b|"
    r"\bmonthly\s+instal(?:l)?ment\b|\binstal(?:l)?ment\s+from\b|"
    r"\bstarting\s+from\b|\bstarting\s+price\b|\bprice\s+from\b|"
    r"\bfrom\s+rm\s*\d|\bharga\s+dari\b|\bmula\s+dari\b|"
    r"定金|订金|预订费|首付|月供|起价"
    r")"
)
_STRONG_CLICKBAIT = re.compile(
    r"(?i)(?:"
    r"\b(?:high\s+)?roi\s*[:\-]?\s*\d+(?:\.\d+)?\s*%|"
    r"\b(?:high\s+)?return\s*[:\-]?\s*\d+(?:\.\d+)?\s*%|"
    r"\bguarantee(?:d)?\s+(?:return|rental|rent|tenant|occupancy|yield)\b|"
    r"\bcash\s*back\b|\bcashback\b|\bbuy\s*1\s*(?:get|free)\s*\d\b|"
    r"\bfree\s+(?:legal|stamp|interior|furnish|furnishing|car\s*park)\b|"
    r"\b0\s*%\s*(?:down\s*payment|d/?p)\b|\bfull\s+loan\b|"
    r"\binstant\s+approval\b|\bno\s+bank\s+check\b|"
    r"保证回酬|包租|现金回扣|零首付|免律师费|送装修"
    r")"
)
_GENERIC_MARKETING = re.compile(
    r"(?i)(?:\bbelow\s+market(?:\s+value)?\b|\burgent\s+sale\b|"
    r"\bmust\s+sell\b|\bserious\s+buyer\b|\bnot\s+auction\b|\bbukan\s+lelong\b|"
    r"\bgood\s+deal\b|\bhot\s+deal\b|\bmurah\b|\bberbaloi\b|"
    r"低于市价|急售|非拍卖|不是拍卖|便宜"
    r")"
)
_PROJECT_TITLE_AD = re.compile(
    r"(?i)(?:"
    r"\brm\s*\d|\broi\b|\bcashback\b|\bcash\s*back\b|【|】|"
    r"\bbuy\s*1\b|\b0\s*%\s*(?:down\s*payment|d/?p)\b|"
    r"\bfree\s+legal\b|\bhigh\s+(?:roi|return)\b|"
    r"\b(?:below|under)\s+market\b|\binvest(?:ment|or)?\b"
    r")"
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(_text(item) for item in value)
    if isinstance(value, dict):
        return " ".join(_text(item) for item in value.values())
    return str(value)


def _json_field(value: Any) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, str):
        return value
    return _text(value)


def _result_snippet(text: str, start: int, end: int, radius: int = 70) -> str:
    return re.sub(r"\s+", " ", text[max(0, start - radius):min(len(text), end + radius)]).strip()


def _is_negated(text: str, start: int, end: int) -> bool:
    left = text[max(0, start - 35):start]
    right = text[end:min(len(text), end + 25)]
    return bool(_NEGATION.search(left) or _NEGATION.search(right))


def _matches(
    text: str, pattern: re.Pattern[str], field: str, *,
    skip_negated: bool = True,
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()
    for match in pattern.finditer(text):
        span = match.span()
        if span in seen:
            continue
        seen.add(span)
        if skip_negated and _is_negated(text, *span):
            continue
        matches.append({
            "field": field,
            "term": match.group(0)[:120],
            "snippet": _result_snippet(text, *span),
        })
    return matches


def listing_text_fields(row: Mapping[str, Any]) -> dict[str, str]:
    """Return searchable text per retained listing field.

    Descriptions/headlines come from a cached listing-detail fetch when
    available; otherwise only the search-card title, address and project are
    inspected.
    """
    title = str(row.get("listing_title") or row.get("project_name") or "")
    description = str(
        row.get("listing_description") or row.get("description")
        or row.get("detail_description") or ""
    )
    headline = str(
        row.get("listing_headline") or row.get("headline")
        or row.get("detail_headline") or ""
    )
    badges = _json_field(row.get("listing_badges") or row.get("detail_badges"))
    features = _json_field(row.get("listing_features") or row.get("detail_features"))
    details = _json_field(row.get("listing_detail_json") or row.get("details_json"))
    detail_extra = " ".join(
        str(value) for value in (
            row.get("detail_property_name"),
            row.get("detail_studio_or_room_text"),
            row.get("agent_agency"),
        ) if value
    )
    return {
        "project_name": str(row.get("project_name") or ""),
        "listing_title": title,
        "headline": headline,
        "description": description,
        "badges": badges,
        "features": features,
        "structured_details": details,
        "address": str(row.get("address") or ""),
        "detail_extra": detail_extra,
    }


def _scan_fields(
    fields: Mapping[str, str], pattern: re.Pattern[str], *, skip_negated: bool = True,
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for field, text in fields.items():
        if text:
            matches.extend(_matches(str(text), pattern, field, skip_negated=skip_negated))
    return matches


def _dedupe_matches(matches: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in matches:
        key = (item["field"], item["term"].lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _has_detail(row: Mapping[str, Any]) -> bool:
    return bool(row.get("detail_fetched_at") or row.get("listing_description"))


def _bedroom_area_mismatch(row: Mapping[str, Any], min_sqft: float) -> bool:
    bedrooms = _as_float(row.get("bedrooms"))
    area = _as_float(row.get("area_sqft"))
    return bool(
        bedrooms and area and bedrooms >= 3
        and (area / bedrooms) < min_sqft
    )


def _invalid_numeric(row: Mapping[str, Any]) -> str | None:
    price = _as_float(row.get("price"))
    area = _as_float(row.get("area_sqft"))
    if price is None or area is None or price <= 0 or area <= 0:
        return "missing or non-positive price/area"
    if not (100 <= area <= 20_000):
        return "implausible built-up area"
    if not (50 <= price / area <= 4_000):
        return "implausible price psf"
    loan = _as_float(row.get("loan_amount"))
    if loan is not None and loan > price * 1.001:
        return "loan exceeds price"
    return None


def _detail_mismatches(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Compare structured search-card fields with the fetched detail page."""
    mismatches: list[dict[str, Any]] = []
    if not _has_detail(row):
        return mismatches
    detail_id = row.get("detail_listing_id") or row.get("detail_listingId")
    listing_id = row.get("listing_id")
    if detail_id and listing_id and str(detail_id) != str(listing_id):
        mismatches.append({
            "field": "listing_id", "card": str(listing_id), "detail": str(detail_id),
        })
        return mismatches

    detail_area = _as_float(row.get("detail_floor_area"))
    card_area = _as_float(row.get("area_sqft"))
    if detail_area and card_area:
        if abs(detail_area - card_area) > max(10.0, card_area * 0.02):
            mismatches.append({
                "field": "floor_area", "card": card_area, "detail": detail_area,
            })
    detail_bed = _as_float(row.get("detail_bedrooms"))
    card_bed = _as_float(row.get("bedrooms"))
    if detail_bed is not None and card_bed is not None and detail_bed != card_bed:
        mismatches.append({
            "field": "bedrooms", "card": card_bed, "detail": detail_bed,
        })
    detail_price = _as_float(row.get("detail_price"))
    card_price = _as_float(row.get("price"))
    if detail_price and card_price and abs(detail_price - card_price) > max(1000, card_price * 0.05):
        mismatches.append({
            "field": "price", "card": card_price, "detail": detail_price,
        })
    detail_name = str(row.get("detail_property_name") or "").strip()
    if detail_name and row.get("project_name") and row.get("state"):
        if identity.canonical_project_id(detail_name, row.get("state")) != identity.canonical_project_id(
            row.get("project_name", ""), row.get("state"),
        ):
            mismatches.append({
                "field": "project_name", "card": row.get("project_name"),
                "detail": detail_name,
            })
    detail_type = str(row.get("detail_listing_type") or "").upper()
    if detail_type and detail_type != "SALE":
        mismatches.append({"field": "listing_type", "detail": detail_type})
    return mismatches


def _page_has_detail_status(row: Mapping[str, Any]) -> str:
    return str(row.get("listing_status") or row.get("detail_status") or "").lower()


def _price_band_penalty(discount_pct: float, bands: list[dict[str, Any]]) -> int:
    clean = sorted(
        ((float(item.get("min_discount_pct", 0)), int(item.get("penalty", 0)))
         for item in bands),
        reverse=True,
    )
    for minimum, penalty in clean:
        if discount_pct >= minimum:
            return penalty
    return 0


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def _robust_comparables(
    pool: list[dict[str, Any]], subject: dict[str, Any],
    cfg: Mapping[str, Any],
) -> dict[str, Any]:
    """Same-project/bedroom/similar-area robust comparable stats for a subject."""
    min_comps = int(cfg.get("min_comparables", 5))
    area_band = float(cfg.get("area_band_pct", 20)) / 100.0
    z_limit = float(cfg.get("robust_z_threshold", 4.0))
    iqr_multiplier = float(cfg.get("iqr_multiplier", 1.5))
    subject_area = _as_float(subject.get("area_sqft"))
    subject_psf = _as_float(subject.get("psf"))
    if subject_psf is None:
        price = _as_float(subject.get("price"))
        subject_psf = price / subject_area if price and subject_area else None
    project_id = subject.get("canonical_project_id")
    bedrooms = subject.get("bedrooms")
    out = {
        "comparable_count": 0,
        "raw_comparable_count": 0,
        "comparable_psf": None,
        "comparable_price": None,
        "median_psf": None,
        "mad_psf": None,
        "iqr_psf": None,
        "price_anomaly_pct": None,
        "price_band_penalty": 0,
        "comp_unit_ids": [],
        "insufficient_evidence": True,
        "subject_psf": subject_psf,
    }
    if not project_id or bedrooms is None or not subject_area or subject_psf is None:
        return out

    candidates = []
    for item in pool:
        if item.get("canonical_project_id") != project_id:
            continue
        if item.get("canonical_unit_id") == subject.get("canonical_unit_id"):
            continue
        if item.get("bedrooms") is None or int(item["bedrooms"]) != int(bedrooms):
            continue
        area = _as_float(item.get("area_sqft"))
        psf = _as_float(item.get("psf"))
        if not area or not psf:
            continue
        if abs(area - subject_area) > max(1.0, subject_area * area_band):
            continue
        candidates.append(item)

    raw_n = len(candidates)
    if raw_n >= 3:
        psfs = [float(item["psf"]) for item in candidates]
        med = statistics.median(psfs)
        mad = statistics.median(abs(x - med) for x in psfs)
        if mad > 0:
            candidates = [
                item for item in candidates
                if abs(float(item["psf"]) - med) / (1.4826 * mad) <= z_limit
            ]
        psfs = [float(item["psf"]) for item in candidates]
        if len(psfs) >= 3:
            q1 = _quantile(psfs, 0.25)
            q3 = _quantile(psfs, 0.75)
            if q1 is not None and q3 is not None:
                iqr = q3 - q1
                if iqr > 0:
                    lower, upper = q1 - iqr_multiplier * iqr, q3 + iqr_multiplier * iqr
                    candidates = [
                        item for item in candidates
                        if lower <= float(item["psf"]) <= upper
                    ]

    out["raw_comparable_count"] = raw_n
    if not candidates:
        return out
    psfs = [float(item["psf"]) for item in candidates]
    median_psf = statistics.median(psfs)
    mad_psf = statistics.median(abs(x - median_psf) for x in psfs)
    q1 = _quantile(psfs, 0.25)
    q3 = _quantile(psfs, 0.75)
    iqr = (q3 - q1) if q1 is not None and q3 is not None else None
    comparable_price = median_psf * subject_area
    anomaly = (median_psf - float(subject_psf)) / median_psf * 100.0 if median_psf else None
    out.update({
        "comparable_count": len(candidates),
        "comparable_psf": round(median_psf, 2),
        "comparable_price": round(comparable_price, 2),
        "median_psf": round(median_psf, 2),
        "mad_psf": round(mad_psf, 2),
        "iqr_psf": round(iqr, 2) if iqr is not None else None,
        "price_anomaly_pct": round(anomaly, 2) if anomaly is not None else None,
        "insufficient_evidence": len(candidates) < min_comps,
    })
    if len(candidates) >= min_comps and anomaly is not None:
        # The displayed anomaly is two-decimal; use the same representation
        # for band thresholds so an exact 25% discount is not lost to binary
        # floating-point (24.999999...).
        out["price_band_penalty"] = _price_band_penalty(
            round(anomaly, 2), cfg.get("price_anomaly_bands", []),
        )
    return out


def _unit_representatives(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """One robust PSF/price observation per canonical unit for comparable use."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        unit_id = row.get("canonical_unit_id")
        if unit_id:
            groups.setdefault(unit_id, []).append(row)
    reps: list[dict[str, Any]] = []
    for unit_id, group in groups.items():
        prices = [float(x["price"]) for x in group if _as_float(x.get("price"))]
        areas = [float(x["area_sqft"]) for x in group if _as_float(x.get("area_sqft"))]
        psfs = [float(x["psf"]) for x in group if _as_float(x.get("psf"))]
        if not prices or not areas or not psfs:
            continue
        sample = group[0]
        reps.append({
            "canonical_unit_id": unit_id,
            "canonical_project_id": sample.get("canonical_project_id"),
            "bedrooms": sample.get("bedrooms"),
            "area_sqft": statistics.median(areas),
            "price": statistics.median(prices),
            "psf": statistics.median(psfs),
        })
    return reps


def _risk_level(score: float, levels: Mapping[str, Any], hard: list[str]) -> str:
    if hard:
        return "CRITICAL"
    if score >= float(levels.get("low_min", 85)):
        return "LOW"
    if score >= float(levels.get("medium_min", 70)):
        return "MEDIUM"
    if score >= float(levels.get("high_min", 50)):
        return "HIGH"
    return "CRITICAL"


def _status_for_flags(hard: list[str], risk_level: str) -> str:
    if hard:
        return "REJECTED"
    if risk_level in {"HIGH", "CRITICAL"}:
        return "MANUAL_REVIEW_REQUIRED"
    return "DETERMINISTIC_ONLY"


def evaluate_listings(
    rows: list[dict[str, Any]],
    config: Mapping[str, Any],
    *,
    details_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    checked_at: str | None = None,
) -> list[dict[str, Any]]:
    """Annotate rows with credibility/risk fields in-place and return them.

    ``rows`` should contain all current sale-ad rows, including duplicate
    advertisements, because comparable counts and duplicate-group detection
    need the full advertisement set. The caller can subsequently deduplicate
    for financial scoring.
    """
    cfg = config.get("credibility", {})
    details_by_id = details_by_id or {}
    checked_at = checked_at or _utc_now()

    # Attach details and canonical identities before building comps.
    for row in rows:
        listing_id = str(row.get("listing_id"))
        detail = details_by_id.get(listing_id)
        if detail:
            _attach_detail(row, detail)
        row.setdefault("canonical_project_id", identity.canonical_project_id(
            row.get("project_name", ""), row.get("state", ""),
        ))
        if not row.get("canonical_unit_id"):
            if not row.get("unit_token"):
                row["unit_token"] = identity.extract_unit_token(
                    row.get("listing_title"), row.get("listing_description"),
                    row.get("listing_headline"), row.get("address"),
                )
            row["canonical_unit_id"] = identity.canonical_unit_id(
                row["canonical_project_id"], row.get("bedrooms"),
                row.get("bathrooms"), row.get("area_sqft"), row.get("price"),
                listing_id=row.get("listing_id"),
                unit_token=row.get("unit_token"),
            )
        price = _as_float(row.get("price"))
        area = _as_float(row.get("area_sqft"))
        row["psf"] = price / area if price and area else None

    # Initial flags that do not depend on comparables.
    hard_by_id: dict[str, list[str]] = {}
    soft_by_id: dict[str, dict[str, Any]] = {}
    texts_by_id: dict[str, dict[str, str]] = {}
    invalid_by_id: dict[str, str | None] = {}
    for row in rows:
        lid = str(row.get("listing_id"))
        fields = listing_text_fields(row)
        texts_by_id[lid] = fields
        hard: list[str] = []
        soft: dict[str, Any] = {}
        invalid_reason = _invalid_numeric(row)
        invalid_by_id[lid] = invalid_reason
        if invalid_reason:
            hard.append("invalid_listing")

        auction_strong = _dedupe_matches(_scan_fields(fields, _STRONG_AUCTION))
        auction_weak = _dedupe_matches(_scan_fields(fields, _WEAK_AUCTION))
        room = _dedupe_matches(_scan_fields(fields, _ROOM_OR_PARTIAL))
        bait = _dedupe_matches(_scan_fields(fields, _BAIT_PRICE))
        click = _dedupe_matches(_scan_fields(fields, _STRONG_CLICKBAIT))
        generic = _dedupe_matches(_scan_fields(fields, _GENERIC_MARKETING, skip_negated=False))
        ad_title = _dedupe_matches(
            _scan_fields({"project_name": fields["project_name"]}, _PROJECT_TITLE_AD,
                         skip_negated=False),
        )
        soft.update({
            "auction_weak": auction_weak,
            "auction_strong": auction_strong,
            "room_partial": room,
            "bait_price_terms": bait,
            "clickbait": click,
            "generic_marketing": generic,
            "project_title_ad": ad_title,
        })
        if auction_strong:
            hard.append("auction_confirmed")
        if room:
            hard.append("room_or_partial")
        status = _page_has_detail_status(row)
        if status in {"inactive", "removed", "not_found"}:
            hard.append("inactive_listing")
        if _detail_mismatches(row):
            hard.append("material_misrepresentation")
        hard_by_id[lid] = hard
        soft_by_id[lid] = soft

    # Comparable pool: exclude hard-excluded listings and count each canonical
    # unit once. Use one representative unit per canonical_unit_id.
    comp_rows = [row for row in rows if not hard_by_id[str(row.get("listing_id"))]]
    representatives = _unit_representatives(comp_rows)
    unit_by_project: dict[str, list[dict[str, Any]]] = {}
    for rep in representatives:
        unit_by_project.setdefault(rep.get("canonical_project_id", ""), []).append(rep)

    # Build duplicate group counts using all raw rows.
    unit_counts: dict[str, int] = {}
    unit_ids_by_unit: dict[str, list[str]] = {}
    for row in rows:
        unit = row.get("canonical_unit_id")
        if not unit:
            continue
        unit_counts[unit] = unit_counts.get(unit, 0) + 1
        unit_ids_by_unit.setdefault(unit, []).append(str(row.get("listing_id")))

    bands = cfg.get("price_anomaly_bands", [])
    penalties_cfg = cfg.get("penalties", {})
    levels = cfg.get("risk_levels", {})
    min_rent_comps = int(cfg.get("min_rental_comparables", 5))
    min_area_per_bed = float(cfg.get("min_area_per_bedroom_sqft", 150))
    stale_days = int(cfg.get("stale_snapshot_days", 90))

    for row in rows:
        lid = str(row.get("listing_id"))
        hard = hard_by_id.get(lid, [])
        soft = soft_by_id.get(lid, {})
        comp = _robust_comparables(
            unit_by_project.get(row.get("canonical_project_id", ""), []), row, cfg,
        )
        reasons: list[str] = list(hard)
        evidence: dict[str, Any] = {
            "hard_flags": hard,
            "auction": {
                "strong": soft.get("auction_strong", []),
                "weak": soft.get("auction_weak", []),
            },
            "room_partial": soft.get("room_partial", []),
            "price_bait_terms": soft.get("bait_price_terms", []),
            "clickbait": soft.get("clickbait", []),
            "generic_marketing": soft.get("generic_marketing", []),
            "project_title_ad": soft.get("project_title_ad", []),
            "detail_mismatches": _detail_mismatches(row),
            "comparables": comp,
            "duplicate_group_size": unit_counts.get(row.get("canonical_unit_id"), 1),
            "duplicate_listing_ids": unit_ids_by_unit.get(row.get("canonical_unit_id"), [lid]),
            "checked_at": checked_at,
        }
        penalty_detail: dict[str, Any] = {
            "hard": 0 if not hard else 100,
            "price_anomaly": comp.get("price_band_penalty", 0),
            "hype_group": 0,
            "uncertainty_group": 0,
            "consistency_group": 0,
            "duplicate": 0,
        }

        # Bait/starting-price confirmation needs deep-discount comparable
        # evidence as well as the language. Without comps it remains an
        # uncertainty/soft flag, not a fraud verdict.
        anomaly = comp.get("price_anomaly_pct")
        bait_terms = soft.get("bait_price_terms", [])
        if bait_terms and anomaly is not None:
            lower = " ".join(item["term"].lower() for item in bait_terms)
            if anomaly >= float(cfg.get("bait_price_min_discount_pct", 45)) and any(
                term in lower for term in (
                    "deposit", "booking", "downpayment", "down payment",
                    "instalment", "installment", "定金", "订金", "首付", "月供",
                )
            ):
                hard.append("bait_price")
                reasons.append("bait_price")
                evidence["hard_flags"] = hard
                evidence["price_is_not_full_unit_price"] = bait_terms
                penalty_detail["hard"] = 100
            elif anomaly >= float(cfg.get("starting_price_min_discount_pct", 25)) and any(
                term in lower for term in (
                    "starting", "from rm", "price from", "harga dari", "mula dari",
                    "起价", "starting price",
                )
            ):
                hard.append("bait_price")
                reasons.append("bait_price")
                evidence["hard_flags"] = hard
                evidence["price_is_not_full_unit_price"] = bait_terms
                penalty_detail["hard"] = 100

        # Hard flags short-circuit soft-group scoring; correlated flags are kept
        # in evidence but do not double count.
        if not hard:
            if comp.get("price_band_penalty"):
                reasons.append("price_anomaly")
            # Hype group: strong ad/clickbait terms and weak auction language
            # are correlated marketing signals, so take the largest, not sum.
            hype = max(
                float(penalties_cfg.get("auction_language", 0)) if soft.get("auction_weak") else 0.0,
                float(penalties_cfg.get("clickbait", 0)) if soft.get("clickbait") else 0.0,
                float(penalties_cfg.get("project_title_advertisement", 0)) if soft.get("project_title_ad") else 0.0,
            )
            hype = min(hype, float(penalties_cfg.get("hype_group_cap", 25)))
            penalty_detail["hype_group"] = round(hype, 2)
            if hype:
                reasons.append("marketing_clickbait")

            # Uncertainty group: weak rental evidence, stale/unverified data,
            # insufficient comparables. Group by max.
            uncertainty = 0.0
            rental_conf = str(row.get("rent_confidence") or "none").lower()
            rent_count = _as_float(row.get("rent_listing_count")) or 0
            if row.get("monthly_rent") is not None:
                if rental_conf in {"low", "none"} or rent_count < min_rent_comps:
                    uncertainty = max(uncertainty, float(penalties_cfg.get("rental_evidence_weak", 0)))
                    reasons.append("rental_evidence_weak")
            status = _page_has_detail_status(row)
            if status not in {"active", "price_changed"}:
                # Age the sale snapshot. A live-active page is current enough;
                # an unverified old snapshot is uncertain.
                age = _age_days(row.get("sale_scraped_at"))
                if age is None or age > stale_days:
                    uncertainty = max(uncertainty, float(penalties_cfg.get("stale_unverified", 0)))
                    reasons.append("stale_unverified")
            if comp.get("insufficient_evidence"):
                uncertainty = max(uncertainty, float(penalties_cfg.get("insufficient_comparables", 0)))
                reasons.append("insufficient_comparables")
            penalty_detail["uncertainty_group"] = round(
                min(uncertainty, float(penalties_cfg.get("uncertainty_group_cap", 20))), 2,
            )

            # Data consistency group.
            consistency = 0.0
            if _bedroom_area_mismatch(row, min_area_per_bed):
                consistency = max(consistency, float(penalties_cfg.get("data_inconsistency", 0)))
                reasons.append("bedroom_area_mismatch")
            gross_yield = _as_float(row.get("gross_yield_pct"))
            if (
                gross_yield is not None
                and gross_yield > float(cfg.get("implausible_gross_yield_pct", 15.0))
            ):
                consistency = max(
                    consistency,
                    float(penalties_cfg.get("implausible_gross_yield", 0)),
                )
                reasons.append("implausible_gross_yield")
            if _is_area_outlier(row, representatives):
                consistency = max(consistency, float(penalties_cfg.get("data_inconsistency", 0)))
                reasons.append("floor_area_outlier")
            if _detail_mismatches(row):
                # Should have been hard, kept for transparency.
                consistency = max(consistency, float(penalties_cfg.get("data_inconsistency", 0)))
            penalty_detail["consistency_group"] = round(
                min(consistency, float(penalties_cfg.get("consistency_group_cap", 20))), 2,
            )

            # Duplicate ads are one unit; do not let them look independent.
            if unit_counts.get(row.get("canonical_unit_id"), 1) > 1:
                penalty_detail["duplicate"] = float(penalties_cfg.get("duplicate_advertisement", 0))
                reasons.append("duplicate_advertisement")
        else:
            penalty_detail["price_anomaly"] = comp.get("price_band_penalty", 0)

        if hard:
            score = 0
        else:
            score = 100.0 - sum(
                penalty_detail[key] for key in (
                    "price_anomaly", "hype_group", "uncertainty_group",
                    "consistency_group", "duplicate",
                )
            )
            score = max(0.0, min(100.0, score))
        risk_level = _risk_level(score, levels, hard)
        requires_manual = bool(
            hard or risk_level in {"HIGH", "CRITICAL"}
            or comp.get("insufficient_evidence")
        )
        verification_status = _status_for_flags(hard, risk_level)
        if row.get("listing_status") == "active":
            verification_status = "LIVE_PAGE_ONLY"
        if hard:
            verification_status = "REJECTED"
        elif risk_level in {"HIGH", "CRITICAL"}:
            verification_status = "MANUAL_REVIEW_REQUIRED"
        verification_source = "deterministic"
        row.update({
            "credibility_score": int(round(score)),
            "risk_level": risk_level,
            "risk_reasons": "; ".join(dict.fromkeys(reasons)),
            "risk_evidence": json.dumps(evidence, ensure_ascii=False, separators=(",", ":")),
            "comparable_price": comp.get("comparable_price"),
            "comparable_psf": comp.get("comparable_psf"),
            "price_anomaly_pct": comp.get("price_anomaly_pct"),
            "comparable_count": comp.get("comparable_count", 0),
            "credibility_eligible": "yes" if not hard else "no",
            "requires_manual_verification": "yes" if requires_manual else "no",
            "verification_status": verification_status,
            "verification_source": verification_source,
            "verification_checked_at": checked_at,
            "_hard_flags": hard,
            "_risk_penalties": penalty_detail,
            "_risk_evidence_obj": evidence,
            "_duplicate_group_size": unit_counts.get(row.get("canonical_unit_id"), 1),
        })
    return rows


def _attach_detail(row: dict[str, Any], detail: Mapping[str, Any]) -> None:
    """Merge a cached/fetched detail page into a row (retain all useful text)."""
    row["listing_title"] = detail.get("title") or row.get("listing_title") or row.get("project_name")
    row["listing_headline"] = detail.get("headline") or ""
    row["listing_description"] = detail.get("description") or ""
    row["listing_badges"] = detail.get("badges") or row.get("listing_badges") or ""
    row["listing_detail_json"] = detail.get("details_json") or details_to_json(detail)
    row["detail_property_name"] = detail.get("property_name") or ""
    row["detail_floor_area"] = detail.get("floor_area")
    row["detail_bedrooms"] = detail.get("bedrooms")
    row["detail_bathrooms"] = detail.get("bathrooms")
    row["detail_price"] = detail.get("price")
    row["detail_listing_type"] = detail.get("listing_type") or ""
    row["detail_studio_or_room_text"] = detail.get("studio_or_room_text") or ""
    row["detail_listing_id"] = detail.get("listing_id")
    row["detail_fetched_at"] = detail.get("fetched_at") or ""
    row["detail_status"] = detail.get("status") or ""
    row["agent_agency"] = detail.get("agent_agency") or row.get("agent_agency") or ""
    row["agent_license"] = detail.get("agent_license") or row.get("agent_license") or ""
    row["agent_verified"] = detail.get("agent_verified")
    if detail.get("status") in {"inactive", "removed", "not_found"}:
        row["listing_status"] = "inactive"
        row.setdefault("live_price", None)
        row["listing_verified_at"] = detail.get("fetched_at") or row.get("listing_verified_at", "")
    elif detail.get("status") == "active":
        row["listing_status"] = "active"
        row["live_price"] = detail.get("price")
        row["listing_verified_at"] = detail.get("fetched_at") or _utc_now()


def details_to_json(detail: Mapping[str, Any]) -> str:
    wanted = {
        key: detail.get(key) for key in (
            "title", "headline", "description", "badges", "details", "amenities",
            "facilities", "property_name", "floor_area", "bedrooms", "bathrooms",
            "price", "price_pretty", "price_type", "tenure_code", "agent", "agency",
            "agent_verified", "listing_type", "studio_or_room_text", "url", "final_url",
        )
    }
    return json.dumps(wanted, ensure_ascii=False, separators=(",", ":"), default=str)


def _age_days(value: Any) -> int | None:
    text = _text(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(timezone.utc) - parsed).days)


def _is_area_outlier(row: Mapping[str, Any], representatives: list[dict[str, Any]]) -> bool:
    area = _as_float(row.get("area_sqft"))
    if not area:
        return False
    same = [
        float(item["area_sqft"]) for item in representatives
        if item.get("canonical_project_id") == row.get("canonical_project_id")
        and item.get("bedrooms") == row.get("bedrooms")
    ]
    if len(same) < 5:
        return False
    median = statistics.median(same)
    return median > 0 and not (0.6 * median <= area <= 1.5 * median)


__all__ = [
    "evaluate_listings",
    "listing_text_fields",
    "details_to_json",
]
