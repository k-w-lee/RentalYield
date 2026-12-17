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
import logging
import math
import re
import statistics
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

import identity
import pg_common as pgb
import evidence as evidence_mod
import price_semantics as price_sem
import reference_engine

log = logging.getLogger(__name__)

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
    r"\b(?:master|single|middle|small)?\s*room\s+(?:for\s+(?:sale|rent|rental)|rental|only)\b|"
    r"\broom\s+rental\b|"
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
    """Clause-aware negation test.

    The old fixed 35-character window let a negation in a different clause
    cancel an auction/room term (or vice versa).  Only the clause containing
    the match is inspected; sentences, commas and contrast conjunctions are
    clause boundaries.
    """
    left_boundary = max(
        text.rfind(ch, 0, start) for ch in ".;!?\n,"
    )
    right_candidates = [
        text.find(ch, end) for ch in ".;!?\n,"
    ]
    right_candidates = [pos for pos in right_candidates if pos != -1]
    right_boundary = min(right_candidates) if right_candidates else len(text)
    clause = text[max(0, left_boundary + 1):right_boundary]
    relative_end = start - max(0, left_boundary + 1)
    relative_start = end - max(0, left_boundary + 1)
    left = clause[max(0, relative_end - 40):max(0, relative_end)]
    right = clause[relative_start:relative_start + 30]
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
    # Broad numeric sanity only.  Investment affordability/PSF plausibility is
    # a separate filter; a luxury property must not be invalid solely because
    # its PSF exceeds an arbitrary global threshold.
    if not (10 <= price / area <= 20_000):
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
        "indicative_anomaly_pct": None,
        "small_sample_review_triggered": False,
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
    if 0 < len(candidates) < min_comps and anomaly is not None:
        threshold = float(cfg.get("small_sample_review_discount_pct", 35.0))
        out["indicative_anomaly_pct"] = round(anomaly, 2)
        out["small_sample_review_triggered"] = bool(anomaly >= threshold)
    return out


def _unit_representatives(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """One evidence-selected row per canonical unit.

    Price, area and PSF are taken from the *same* selected advertisement so
    they can never form an internally inconsistent synthetic unit.  Selection
    is by evidence quality, recency and identity, never by highest score or
    lowest price; identical credible price disagreements are flagged.
    """
    representatives, _groups = reference_engine.build_unit_representatives(
        list(rows), {},
    )
    return representatives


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
    reference_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Annotate rows with credibility/risk fields and evidence states.

    Ordered processing:
      1. raw validity and semantic classification;
      2. first independent reference construction;
      3. bait/material ambiguity resolution;
      4. final reference rebuild excluding rejected advertisements;
      5. final comparable statistics and investment scoring.

    Rejected advertisements therefore cannot remain in another property's
    final reference population.  All selection and aggregation is keyed by
    listing/unit identity and sorted, so decisions are invariant to input row
    order.
    """
    cfg = config.get("credibility", {})
    details_by_id = details_by_id or {}
    checked_at = checked_at or _utc_now()
    now = evidence_mod.parse_time(checked_at)

    pool_rows: list[dict[str, Any]] = list(rows)
    if reference_rows:
        by_listing: dict[str, dict[str, Any]] = {}
        for item in [*rows, *reference_rows]:
            key = str(item.get("listing_id") or id(item))
            by_listing.setdefault(key, item)
        pool_rows = list(by_listing.values())

    # Attach details, canonical identities and numeric PSF.
    for row in rows:
        listing_id = str(row.get("listing_id"))
        detail = details_by_id.get(listing_id)
        if detail:
            _attach_detail(row, detail)
        if not row.get("canonical_project_id"):
            identity_info = identity.project_identity(row)
            row["canonical_project_id"] = identity_info["canonical_project_id"]
            if not row.get("project_identity_status"):
                row["project_identity_status"] = identity_info["status"]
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

    hard_by_id: dict[str, list[str]] = {}
    soft_by_id: dict[str, dict[str, Any]] = {}
    fields_by_id: dict[str, dict[str, str]] = {}
    mismatch_by_id: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        lid = str(row.get("listing_id"))
        fields = listing_text_fields(row)
        fields_by_id[lid] = fields
        hard: list[str] = []
        soft: dict[str, Any] = {}
        invalid_reason = _invalid_numeric(row)
        if invalid_reason:
            hard.append("invalid_listing")
        semantic_status = price_sem.semantic_status_for_row(row)
        semantic_type = str(row.get("price_semantic_type") or "")
        if semantic_status == price_sem.INVALID:
            hard.append("invalid_price_semantics")
            if semantic_type in {
                price_sem.DEPOSIT, price_sem.BOOKING_FEE,
                price_sem.MONTHLY_INSTALMENT, price_sem.MONTHLY_RENT,
                price_sem.ROOM_OR_PARTIAL_SHARE,
            }:
                hard.append("bait_price")
        if semantic_type == price_sem.AUCTION_RESERVE:
            hard.append("auction_confirmed")
        if semantic_type == price_sem.STARTING_FROM:
            soft["starting_price_unresolved"] = True
        if semantic_status == price_sem.UNRESOLVED and semantic_type not in {
            price_sem.STARTING_FROM, price_sem.AUCTION_RESERVE,
        }:
            soft["semantic_price_unresolved"] = True
        identity_status = str(row.get("project_identity_status") or "").upper()
        if identity_status == "AMBIGUOUS" or row.get("project_identity_ambiguous"):
            hard.append("project_identity_ambiguous")
        auction_strong = _dedupe_matches(_scan_fields(fields, _STRONG_AUCTION))
        auction_weak = _dedupe_matches(_scan_fields(fields, _WEAK_AUCTION))
        room = _dedupe_matches(_scan_fields(fields, _ROOM_OR_PARTIAL))
        bait = _dedupe_matches(_scan_fields(fields, _BAIT_PRICE))
        click = _dedupe_matches(_scan_fields(fields, _STRONG_CLICKBAIT))
        generic = _dedupe_matches(
            _scan_fields(fields, _GENERIC_MARKETING, skip_negated=False)
        )
        ad_title = _dedupe_matches(
            _scan_fields(
                {"project_name": fields["project_name"]}, _PROJECT_TITLE_AD,
                skip_negated=False,
            ),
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
        mismatches = _detail_mismatches(row)
        mismatch_by_id[lid] = mismatches
        non_price = [item for item in mismatches if item.get("field") != "price"]
        if non_price:
            hard.append("material_misrepresentation")
        elif mismatches:
            soft["live_price_changed"] = mismatches
        hard_by_id[lid] = hard
        soft_by_id[lid] = soft

    for row in rows:
        row["_hard_flags"] = hard_by_id[str(row.get("listing_id"))]
    log.info("credibility: initial validation complete (%s rows)", len(rows))

    # Preliminary reference.  It is used only to resolve bait/starting-price
    # ambiguity; the final reference is rebuilt after all hard decisions.
    reference_engine.build_reference_evidence(
        rows, config, now=now, reference_rows=pool_rows,
    )
    log.info("credibility: preliminary reference complete")

    # Resolve bait semantics.  A supported whole-unit price is never rejected
    # merely because its description mentions a booking fee.  Legacy rows
    # without retained semantic fields fall back to the old discount +
    # language rule, without overriding a validated structured price.
    default_bait = float(cfg.get("bait_price_min_discount_pct", 45))
    starting_discount = float(cfg.get("starting_price_min_discount_pct", 25))
    for row in rows:
        lid = str(row.get("listing_id"))
        hard = hard_by_id.get(lid, [])
        soft = soft_by_id.get(lid, {})
        anomaly = row.get("price_anomaly_pct")
        bait_terms = soft.get("bait_price_terms", [])
        semantic_status = price_sem.semantic_status_for_row(row)
        has_semantic_fields = bool(
            row.get("price_semantic_type") or row.get("price_semantic_status")
        )
        if bait_terms and anomaly is not None and not has_semantic_fields:
            lower = " ".join(item["term"].lower() for item in bait_terms)
            if anomaly >= default_bait and any(
                term in lower for term in (
                    "deposit", "booking", "downpayment", "down payment",
                    "instalment", "installment", "定金", "订金", "首付", "月供",
                )
            ):
                hard.append("bait_price")
            elif anomaly >= starting_discount and any(
                term in lower for term in (
                    "starting", "from rm", "price from", "harga dari",
                    "mula dari", "起价", "starting price",
                )
            ):
                hard.append("bait_price")
        elif bait_terms and semantic_status == price_sem.INVALID:
            hard.append("bait_price")
        hard_by_id[lid] = list(dict.fromkeys(hard))
        row["_hard_flags"] = hard_by_id[lid]

    # Final reference population excludes all finally rejected ads.
    log.info("credibility: bait/ambiguity resolution complete")
    reference_engine.build_reference_evidence(
        rows, config, now=now, reference_rows=pool_rows,
    )
    log.info("credibility: final reference complete")

    # Duplicate group counts use every raw advertisement.
    unit_counts: dict[str, int] = {}
    unit_ids_by_unit: dict[str, list[str]] = {}
    for row in rows:
        unit = row.get("canonical_unit_id")
        if not unit:
            continue
        unit_counts[unit] = unit_counts.get(unit, 0) + 1
        unit_ids_by_unit.setdefault(unit, []).append(str(row.get("listing_id")))

    penalties_cfg = cfg.get("penalties", {})
    levels = cfg.get("risk_levels", {})
    min_rent_comps = int(cfg.get("min_rental_comparables", 5))
    min_area_per_bed = float(cfg.get("min_area_per_bedroom_sqft", 150))
    stale_days = int(cfg.get("stale_snapshot_days", 90))
    representatives, _groups = reference_engine.build_unit_representatives(
        [row for row in rows if not hard_by_id.get(str(row.get("listing_id")))],
        config,
    )
    area_index: dict[tuple[str, Any], list[float]] = {}
    for rep in representatives:
        area = _as_float(rep.get("area_sqft"))
        if area:
            key = (rep.get("canonical_project_id"), rep.get("bedrooms"))
            area_index.setdefault(key, []).append(area)

    for row in rows:
        lid = str(row.get("listing_id"))
        hard = hard_by_id.get(lid, [])
        soft = soft_by_id.get(lid, {})
        reasons: list[str] = list(hard)
        material_reasons: list[str] = []
        if hard:
            material_reasons.extend(hard)
        if row.get("small_sample_review_triggered"):
            reasons.append("small_sample_price_discrepancy")
            material_reasons.append("small_sample_price_discrepancy")
        if row.get("cluster_review"):
            reasons.append("cluster_contamination_review")
            material_reasons.append("cluster_contamination_review")
        if row.get("reference_insufficient") or row.get("reference_basis") in {
            "INSUFFICIENT", "REFERENCE_INSUFFICIENT",
        }:
            reasons.append("reference_insufficient")
        if soft.get("starting_price_unresolved"):
            reasons.append("starting_price_unresolved")
            material_reasons.append("starting_price_unresolved")
        if soft.get("semantic_price_unresolved"):
            reasons.append("price_semantics_unresolved")
            material_reasons.append("price_semantics_unresolved")
        if soft.get("live_price_changed"):
            reasons.append("live_price_changed")
            material_reasons.append("live_price_changed")
        if row.get("project_identity_status") == "AMBIGUOUS":
            material_reasons.append("project_identity_ambiguous")
        if row.get("unit_price_conflict"):
            reasons.append("unit_price_conflict")
            material_reasons.append("unit_price_conflict")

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
            "detail_mismatches": mismatch_by_id.get(lid, []),
            "comparables": row.get("reference_evidence") or {},
            "duplicate_group_size": unit_counts.get(row.get("canonical_unit_id"), 1),
            "duplicate_listing_ids": unit_ids_by_unit.get(
                row.get("canonical_unit_id"), [lid]
            ),
            "checked_at": checked_at,
        }
        penalty_detail: dict[str, Any] = {
            "hard": 0 if not hard else 100,
            "price_anomaly": row.get("price_band_penalty", 0) or 0,
            "hype_group": 0,
            "uncertainty_group": 0,
            "consistency_group": 0,
            "duplicate": 0,
        }
        if not hard:
            if penalty_detail["price_anomaly"]:
                reasons.append("price_anomaly")
            hype = max(
                float(penalties_cfg.get("auction_language", 0))
                if soft.get("auction_weak") else 0.0,
                float(penalties_cfg.get("clickbait", 0))
                if soft.get("clickbait") else 0.0,
                float(penalties_cfg.get("project_title_advertisement", 0))
                if soft.get("project_title_ad") else 0.0,
            )
            hype = min(hype, float(penalties_cfg.get("hype_group_cap", 25)))
            penalty_detail["hype_group"] = round(hype, 2)
            if hype:
                reasons.append("marketing_clickbait")

            uncertainty = 0.0
            rental_conf = str(row.get("rent_confidence") or "none").lower()
            compatible = row.get("compatible_rent_count")
            if compatible is None:
                compatible = row.get("rent_sample_count")
            if compatible is None:
                # Legacy rows remain auditable; project-wide advertisement
                # counts are not presented as compatible sample counts.
                compatible = row.get("rent_listing_count")
            rent_count = _as_float(compatible) or 0
            if row.get("monthly_rent") is not None:
                if rental_conf in {"low", "none", "indicative"} or rent_count < min_rent_comps:
                    uncertainty = max(
                        uncertainty,
                        float(penalties_cfg.get("rental_evidence_weak", 0)),
                    )
                    reasons.append("rental_evidence_weak")
            status = _page_has_detail_status(row)
            if status not in {"active", "price_changed"}:
                age = _age_days(row.get("sale_scraped_at"))
                if age is None or age > stale_days:
                    uncertainty = max(
                        uncertainty,
                        float(penalties_cfg.get("stale_unverified", 0)),
                    )
                    reasons.append("stale_unverified")
            if row.get("reference_insufficient") or row.get("comparable_count", 0) < int(
                cfg.get("min_comparables", 5)
            ):
                reasons.append("insufficient_comparables")
                uncertainty = max(
                    uncertainty,
                    float(penalties_cfg.get("insufficient_comparables", 0)),
                )
            penalty_detail["uncertainty_group"] = round(
                min(
                    uncertainty,
                    float(penalties_cfg.get("uncertainty_group_cap", 20)),
                ),
                2,
            )

            consistency = 0.0
            if _bedroom_area_mismatch(row, min_area_per_bed):
                consistency = max(
                    consistency,
                    float(penalties_cfg.get("data_inconsistency", 0)),
                )
                reasons.append("bedroom_area_mismatch")
            gross_yield = _as_float(row.get("gross_yield_pct"))
            if gross_yield is not None and gross_yield > float(
                cfg.get("implausible_gross_yield_pct", 15.0)
            ):
                consistency = max(
                    consistency,
                    float(penalties_cfg.get("implausible_gross_yield", 0)),
                )
                reasons.append("implausible_gross_yield")
            if _is_area_outlier(row, representatives, area_index):
                consistency = max(
                    consistency,
                    float(penalties_cfg.get("data_inconsistency", 0)),
                )
                reasons.append("floor_area_outlier")
            penalty_detail["consistency_group"] = round(
                min(
                    consistency,
                    float(penalties_cfg.get("consistency_group_cap", 20)),
                ),
                2,
            )
            if unit_counts.get(row.get("canonical_unit_id"), 1) > 1:
                penalty_detail["duplicate"] = float(
                    penalties_cfg.get("duplicate_advertisement", 0)
                )
                reasons.append("duplicate_advertisement")
        if hard:
            score = 0.0
        else:
            score = 100.0 - sum(
                penalty_detail[key] for key in (
                    "price_anomaly", "hype_group", "uncertainty_group",
                    "consistency_group", "duplicate",
                )
            )
            score = max(0.0, min(100.0, score))
        risk_level = _risk_level(score, levels, hard)
        material_reasons = list(dict.fromkeys(material_reasons))
        requires_manual = bool(material_reasons or hard)
        verification_status = _status_for_flags(hard, risk_level)
        if row.get("listing_status") == "active":
            verification_status = "LIVE_PAGE_ONLY"
        if hard:
            verification_status = "REJECTED"
        elif risk_level in {"HIGH", "CRITICAL"}:
            verification_status = "MANUAL_REVIEW_REQUIRED"
        evidence["price_provenance"] = {
            "price": row.get("price"),
            "raw_price_primary": row.get("raw_price_primary"),
            "raw_price_fallback": row.get("raw_price_fallback"),
            "raw_price_display": row.get("raw_price_display"),
            "price_semantic_type": row.get("price_semantic_type"),
            "price_semantic_status": row.get("price_semantic_status"),
            "price_parser_reasons": row.get("price_parser_reasons"),
        }
        evidence["decision_reasons"] = list(dict.fromkeys(reasons))
        evidence["verification_method"] = "deterministic"
        evidence["evidence_nature"] = (
            "unresolved"
            if row.get("small_sample_review_triggered")
            or row.get("cluster_review")
            or soft.get("semantic_price_unresolved")
            or soft.get("starting_price_unresolved")
            else ("direct" if hard else "indirect")
        )
        row.update({
            "credibility_score": int(round(score)),
            "risk_level": risk_level,
            "risk_reasons": "; ".join(dict.fromkeys(reasons)),
            "risk_evidence": json.dumps(
                evidence, ensure_ascii=False, separators=(",", ":")
            ),
            "credibility_eligible": "yes" if not hard else "no",
            "requires_manual_verification": "yes" if requires_manual else "no",
            "material_review_required": bool(material_reasons),
            "material_review_reasons": "; ".join(material_reasons),
            "_material_review_reasons": material_reasons,
            "verification_status": verification_status,
            "verification_source": "deterministic",
            "verification_checked_at": checked_at,
            "_hard_flags": hard,
            "_risk_penalties": penalty_detail,
            "_risk_evidence_obj": evidence,
            "_duplicate_group_size": unit_counts.get(row.get("canonical_unit_id"), 1),
        })
    # Shared evidence states are attached after the final reference pass.
    for row in rows:
        evidence_mod.qualify_row(row, config, now=now)
    log.info("credibility: final evidence qualification complete")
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


def _is_area_outlier(
    row: Mapping[str, Any], representatives: list[dict[str, Any]],
    area_index: Mapping[tuple[str, Any], list[float]] | None = None,
) -> bool:
    area = _as_float(row.get("area_sqft"))
    if not area:
        return False
    if area_index is not None:
        same = list(area_index.get(
            (row.get("canonical_project_id"), row.get("bedrooms")), []
        ))
    else:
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
