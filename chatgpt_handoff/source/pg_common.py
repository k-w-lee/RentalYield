#!/usr/bin/env python3
"""Shared PropertyGuru URL, JSON and project-name helpers.

Centralising these rules avoids the previous situation where the sale scraper
and discovery module built subtly different URLs.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from datetime import date
from typing import Any, Iterable, Iterator, Mapping

from bs4 import BeautifulSoup

import price_semantics as price_sem

PROPERTY_TYPE_CODES = ("APT", "CONDO", "FLAT", "SRES")
PROPERTY_TYPE_LABELS = {
    "APT": "Apartment",
    "CONDO": "Condominium",
    "FLAT": "Flat",
    "SRES": "Service Residence",
}
ALLOWED_PROPERTY_TYPES = {
    "apartment",
    "condominium",
    "condo",
    "flat",
    "service residence",
    "serviced residence",
    "serviced apartment",
}
DEFAULT_MAINTENANCE_PSF = {
    "service residence": 0.40,
    "serviced residence": 0.40,
    "serviced apartment": 0.40,
    "condominium": 0.35,
    "condo": 0.35,
    "apartment": 0.25,
    "flat": 0.15,
}

# Words that do not distinguish one project from another. Stripped on both
# sides of a sale-title vs rent-title comparison.
_GENERIC_PROJECT_TOKENS = {
    "the", "a", "an", "condominium", "condominiums", "condo", "condos",
    "apartment", "apartments", "residence", "residences", "residensi",
    "service", "serviced", "suite", "suites", "tower", "towers", "development",
    "project", "phase", "block", "unit", "property", "properties", "new",
    "launch", "for", "sale", "rent", "at", "by", "and", "of", "in", "on",
}
_VARIANT_SUFFIX_TOKENS = {
    "duplex", "flat", "avenue", "premium", "commercial", "v", "ii", "iii",
    "iv", "vi", "vii", "viii", "ix", "x",
}


def current_year() -> int:
    return date.today().year


def area_key(state: str, area_name: str) -> str:
    """State-qualified area key.

    Seven names (Ampang, Batu Caves, Cheras, Gombak, Kepong, Sentul,
    Ulu Kelang) occur in both KL and Selangor. Keying discovery/state data by
    area name alone silently merged those rows.
    """
    return f"{state}::{area_name}"


def build_search_url(
    listing_type: str,
    page: int = 1,
    *,
    district_code: str | None = None,
    freetext: str | None = None,
    config: Mapping[str, Any] | None = None,
    include_price: bool | None = None,
    purpose: str = "acquisition",
) -> str:
    """Build a correctly-filtered PropertyGuru search URL.

    Location filtering:
      * ``district_code``: tight district filter.
      * ``freetext``: PG's keyword parameter. This is what actually filters
        free-text searches; ``_freetextDisplay`` alone is ignored by PG's
        search backend and returned every listing in Malaysia.

    Do not pass both: in practice PG drops the keyword filter when a district
    code is present, which silently broadens a project search to a whole
    district. Callers should choose one mode.
    """
    if listing_type not in {"sale", "rent"}:
        raise ValueError("listing_type must be 'sale' or 'rent'")
    if purpose not in {"acquisition", "market_reference"}:
        raise ValueError("purpose must be 'acquisition' or 'market_reference'")
    if district_code and freetext:
        raise ValueError("Use either district_code or freetext, not both")

    cfg = (config or {}).get("scraper", {})
    if include_price is None:
        include_price = listing_type == "sale" and purpose == "acquisition"
    if purpose == "market_reference":
        # Reference searches deliberately use no investor-budget filter.
        include_price = False

    max_year = current_year()
    if listing_type == "sale":
        min_year = int(cfg.get("min_top_year_sale", 2009))
        params: list[tuple[str, str]] = [("listingType", "sale"), ("page", str(page))]
        if district_code:
            params.append(("districtCode", district_code))
        if freetext:
            params.append(("freetext", freetext))
        params.extend((
            ("propertyTypeGroup", "N"),
            *[("propertyTypeCode", code) for code in PROPERTY_TYPE_CODES],
            ("isCommercial", "false"),
            ("minTopYear", str(min_year)),
            ("maxTopYear", str(max_year)),
        ))
        if include_price:
            params.extend((
                ("minPrice", str(int(cfg.get("min_price", 100_000)))),
                ("maxPrice", str(int(cfg.get("max_price", 1_000_000)))),
            ))
    else:
        min_year = int(cfg.get("min_top_year_rent", 2008))
        params = [("listingType", "rent"), ("page", str(page))]
        if district_code:
            params.append(("districtCode", district_code))
        if freetext:
            params.append(("freetext", freetext))
        params.extend((
            ("propertyTypeGroup", "N"),
            *[("propertyTypeCode", code) for code in PROPERTY_TYPE_CODES],
            ("isCommercial", "false"),
            ("minTopYear", str(min_year)),
            ("maxTopYear", str(max_year)),
        ))

    return f"https://www.propertyguru.com.my/property-for-{listing_type}?{urllib.parse.urlencode(params)}"


def extract_next_data(html: str) -> dict[str, Any] | None:
    """Return the Next.js page props payload, or None if unavailable."""
    soup = BeautifulSoup(html, "lxml")
    node = soup.find("script", id="__NEXT_DATA__")
    if not node or not node.string:
        return None
    try:
        return json.loads(node.string)
    except json.JSONDecodeError:
        return None


def extract_page_payload(html: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Return (pageData, parsed JSON).

    Handles both the older shape (``pageProps.pageData``) and the current shape
    where ``pageData.data`` contains the results. ``resultCount`` is read from
    pageData first and then from data as a fallback.
    """
    data = extract_next_data(html)
    if not data:
        return None, {}
    page_props = data.get("props", {}).get("pageProps", {})
    page_data = page_props.get("pageData", {})
    if not isinstance(page_data, dict):
        return None, data
    return page_data, data


def page_listings(page_data: Mapping[str, Any]) -> list[dict[str, Any]]:
    return page_data.get("data", {}).get("listingsData", []) or []


def page_result_count(page_data: Mapping[str, Any]) -> int:
    count = page_data.get("resultCount")
    if count is None:
        count = page_data.get("data", {}).get("resultCount")
    try:
        return int(count or 0)
    except (TypeError, ValueError):
        return 0


def flatten_features(features: Iterable[Any] | None) -> Iterator[dict[str, Any]]:
    """Yield listing feature dicts, flattening the nested card-v2 arrays."""
    if not features:
        return
    for item in features:
        if isinstance(item, list):
            yield from flatten_features(item)
        elif isinstance(item, dict):
            yield item


def parse_listing_features(features: Iterable[Any] | None) -> dict[str, Any]:
    """Extract bedrooms/bathrooms/area/type/tenure/build year from features.

    Works with both flat feature objects and the current
    ``[[{dataAutomationId: 'listing-card-v2-bedrooms', ...}, ...], {...}]``
    shape. The previous code skipped arrays, so build year/tenure/type were
    silently lost.
    """
    parsed: dict[str, Any] = {}
    for item in flatten_features(features):
        aid = str(item.get("dataAutomationId") or "").lower()
        text = str(item.get("text") or "").replace("\u00a0", " ").strip()
        if not text:
            continue
        if "bedroom" in aid:
            bedroom = parse_bedroom_text(text)
            if "bedrooms" not in parsed and bedroom["bedrooms"] is not None:
                parsed["bedrooms"] = bedroom["bedrooms"]
                parsed["bedrooms_raw"] = bedroom["bedrooms_raw"]
                parsed["bedrooms_status"] = bedroom["bedrooms_status"]
        elif "bathroom" in aid:
            match = re.search(r"\d+", text)
            if match and "bathrooms" not in parsed:
                parsed["bathrooms"] = int(match.group())
        elif "area" in aid:
            area = parse_area_text(text)
            if "area_sqft" not in parsed and area["area_sqft"] is not None:
                parsed["area_sqft"] = area["area_sqft"]
                parsed["area_source_value"] = area["area_source_value"]
                parsed["area_source_unit"] = area["area_source_unit"]
                parsed["area_unit_status"] = area["area_unit_status"]
            elif "area_raw" not in parsed and area["area_source_value"] is not None:
                parsed["area_raw"] = area["area_source_value"]
                parsed["area_source_unit"] = area["area_source_unit"]
                parsed["area_unit_status"] = area["area_unit_status"]
        elif "unit-type" in aid or "property-type" in aid:
            parsed.setdefault("property_type", text)
        elif "tenure" in aid:
            parsed.setdefault("tenure", text)
        elif "build-year" in aid or "build year" in aid:
            match = re.search(r"(\d{4})", text)
            if match:
                parsed.setdefault("build_year", int(match.group(1)))
    return parsed


_AREA_TEXT = re.compile(
    r"(?i)(?P<number>-?\d[\d,]*(?:\.\d+)?)\s*"
    r"(?P<unit>sq\.?\s*ft\.?|sqft|square\s*feet|square\s*foot|sf|"
    r"sq\.?\s*m\.?|sqm|m2|m²|square\s*met(?:er|re)s?|meter\s*persegi|"
    r"kaki\s*persegi)?"
)
_SQFT_UNITS = {"sqft", "sq ft", "sq.ft", "sq. ft", "square feet", "square foot", "sf", "kaki persegi"}
_SQM_UNITS = {"sqm", "sq m", "m2", "m²", "square metre", "square meter", "square metres", "square meters", "meter persegi"}
SQFT_PER_SQM = 10.7639104167


def parse_area_text(text: Any) -> dict[str, Any]:
    """Parse an area string and validate its measurement unit.

    Square metres are converted only when the original unit is known.
    Unknown units are retained for audit but never silently assumed to be
    sqft.
    """
    value = str(text or "").replace("\u00a0", " ").strip()
    out = {
        "area_sqft": None,
        "area_source_value": None,
        "area_source_unit": "",
        "area_unit_status": "unknown",
    }
    if not value:
        return out
    match = _AREA_TEXT.search(value)
    if not match:
        return out
    try:
        number = float(match.group("number").replace(",", ""))
    except ValueError:
        return out
    if number <= 0:
        out["area_source_value"] = number
        out["area_unit_status"] = "invalid"
        return out
    raw_unit = re.sub(r"\s+", " ", (match.group("unit") or "").strip().lower())
    normalized_unit = raw_unit.replace(".", "")
    out["area_source_value"] = number
    out["area_source_unit"] = raw_unit
    if normalized_unit in {u.replace(".", "") for u in _SQFT_UNITS} or raw_unit in _SQFT_UNITS:
        out["area_sqft"] = number
        out["area_unit_status"] = "sqft"
    elif normalized_unit in {u.replace(".", "") for u in _SQM_UNITS} or raw_unit in _SQM_UNITS:
        out["area_sqft"] = number * SQFT_PER_SQM
        out["area_unit_status"] = "sqm_converted"
    else:
        out["area_unit_status"] = "unknown"
    return out


def parse_bedroom_text(text: Any) -> dict[str, Any]:
    """Parse raw bedroom/layout text without silently truncating it.

    ``0`` means studio.  ``None`` means genuinely unknown.  A value like
    ``3+1`` is retained verbatim and represented as four total rooms (the
    sum) with status ``composite`` rather than silently becoming three.
    """
    raw = str(text or "").replace("\u00a0", " ").strip()
    out = {
        "bedrooms": None,
        "bedrooms_raw": raw,
        "bedrooms_status": "unknown",
    }
    if not raw:
        return out
    lowered = raw.lower()
    if "studio" in lowered or lowered in {"0", "0br", "0 br"}:
        out["bedrooms"] = 0
        out["bedrooms_status"] = "studio"
        return out
    if re.fullmatch(r"-1(?:\.0+)?", lowered) or lowered in {"na", "n/a", "unknown"}:
        return out
    composite = re.fullmatch(r"\s*(\d+)\s*\+\s*(\d+)\s*", lowered)
    if composite:
        # "3+1" is normally three bedrooms plus a study/den.  Retain the
        # complete raw text and status so the composite is never silent.
        out["bedrooms"] = int(composite.group(1))
        out["bedrooms_status"] = "composite"
        return out
    number = re.search(r"-?\d+(?:\.\d+)?", lowered)
    if not number:
        return out
    try:
        value = float(number.group(0))
    except ValueError:
        return out
    if value < 0:
        return out
    if value.is_integer():
        out["bedrooms"] = int(value)
        out["bedrooms_status"] = "studio" if value == 0 else "known"
    else:
        # Do not silently truncate a non-integral count.
        out["bedrooms"] = None
        out["bedrooms_status"] = "non_integral"
    return out


def parse_build_year_from_badges(badges: Iterable[Any] | None) -> int | None:
    for badge in badges or []:
        if not isinstance(badge, dict):
            continue
        text = str(badge.get("text") or "")
        match = re.search(r"(?:completion|completed|built)\s*:?\s*(\d{4})", text, re.I)
        if match:
            return int(match.group(1))
    return None


def parse_price_details(
    entry: Mapping[str, Any],
    *,
    listing_purpose: str = "sale",
    observed_at: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Backward-compatible entry point to the provenance-aware parser."""
    return price_sem.parse_price_details(
        entry, listing_purpose=listing_purpose,
        observed_at=observed_at, config=config,
    )


def parse_price(entry: Mapping[str, Any]) -> float:
    """Legacy numeric wrapper.

    New code should call :func:`parse_price_details` (or scraper's
    ``parse_sale_listing``) and use the semantic status.  This wrapper
    returns a positive value only when the value is a supported or unresolved
    monetary amount; deposit/booking-fee/monthly-instalment values are not
    silently turned into whole-unit sale prices.
    """
    details = parse_price_details(entry, listing_purpose="sale")
    if details.get("price_semantic_status") == price_sem.INVALID:
        return 0.0
    value = details.get("price")
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if number > 0 else 0.0


def listing_type_code(entry: Mapping[str, Any]) -> str | None:
    """Return SALE/RENT/NEW etc. if the card exposes it."""
    listing_data = entry.get("listingData", {}) or {}
    property_data = listing_data.get("property", {}) or {}
    return (
        listing_data.get("typeCode")
        or property_data.get("typeCode")
        or None
    )


def normalize_state(state: str | None) -> str:
    return re.sub(r"[^a-z]", "", str(state or "").lower())


def state_matches(region_text: str | None, expected_state: str | None) -> bool:
    """Compare PG's region text with the project state.

    Unknown/missing regions are treated as a match to avoid discarding valid
    listings; a known mismatch (e.g. a Johor result in a Selangor area) is
    rejected.
    """
    if not region_text or not expected_state:
        return True
    expected = normalize_state(expected_state)
    actual = normalize_state(region_text)
    if not expected or not actual:
        return True
    return expected == actual


def normalize_project_name(name: str) -> tuple[str, tuple[str, ...]]:
    """Return (compact alphanumeric key, distinctive tokens).

    Generic strata/property words (residence, condo, tower, etc.) are removed
    so "The Sentral Residences" and "Sentral Residences" compare equal, while
    phase/tower/block numbers remain and keep distinct projects apart.

    A location suffix after "@" is ignored, because the same project is often
    written both with and without it (e.g. "Casa Green @ Bukit Jalil"). Plain
    parenthetical aliases without digits are also ignored. Parentheticals
    containing numbers (possible phase/tower) are preserved.
    """
    text = str(name or "").lower()
    # Ignore an "@ location" suffix only when the part before it still has a
    # distinctive project name. In "Service Residence @ Plaza Arkadia" the
    # prefix is generic, so keep the real name after the @.
    if "@" in text:
        before, after = text.split("@", 1)
        before_tokens = [
            token for token in re.sub(r"[\W_]+", " ", before).split()
            if token
        ]
        if any(token not in _GENERIC_PROJECT_TOKENS for token in before_tokens):
            text = before
        else:
            text = f"{before} {after}"
    text = re.sub(r"\((?![^)]*\d)[^)]*\)", " ", text)
    text = text.replace("&", " and ")
    text = re.sub(r"[\W_]+", " ", text)
    tokens = [token for token in text.split() if token]
    # Drop immediate duplicate words: agents sometimes repeat a project name
    # ("Solaris Dutamas Solaris Dutamas").
    collapsed: list[str] = []
    for token in tokens:
        if not collapsed or collapsed[-1] != token:
            collapsed.append(token)
    distinctive = tuple(token for token in collapsed if token not in _GENERIC_PROJECT_TOKENS)
    if not distinctive:
        distinctive = tuple(collapsed)
    return "".join(distinctive), distinctive


def project_matches(listing_title: str, project_name: str) -> bool:
    """Conservative sale-project / rent-title matcher.

    The old matcher accepted any two shared words, which mapped one listing to
    several unrelated projects. This version requires:

    * an exact match after ignoring "@" location suffixes and non-numeric
      parentheticals; or
    * a multi-word prefix representing at least half of the longer name,
      provided the extra suffix contains no number/phase/variant token
      (so "Le Nouvel" may match "Le Nouvel KLCC", but "OUG Parklane" must not
      inherit "OUG Parklane Phase 2" and "Sunway Geo" must not absorb an
      "Avenue" or "Flat" project).
    """
    compact_a, tokens_a = normalize_project_name(listing_title)
    compact_b, tokens_b = normalize_project_name(project_name)
    if not compact_a or not compact_b:
        return False
    if compact_a == compact_b:
        return True
    if not tokens_a or not tokens_b:
        return False
    short, long_ = (
        (tokens_a, tokens_b) if len(compact_a) <= len(compact_b)
        else (tokens_b, tokens_a)
    )
    if len(short) < 2 or long_[:len(short)] != short:
        return False
    if len(short) / len(long_) < 0.5:
        return False
    for token in long_[len(short):]:
        if any(ch.isdigit() for ch in token):
            return False
        if token in _VARIANT_SUFFIX_TOKENS:
            return False
    return True


_MARKETING_PATTERNS = re.compile(
    r"(?i)(below\s*market|cash\s*back|cashback|high\s*roi|\broi\s*\d|"
    r"buy\s*1\s*(get|free)|lelong|auction|zero\s*d/?p|0\s*%\s*(d/?p|down\s*payment|downpayment)|"
    r"ready\s*tenant|cover\s*installment|free\s*mot|full\s*loan|investor|investment|"
    r"airbnb\s*(hotspot|layout|investment)|foreigner\s*friendly|mm2h|below\s*value)",
)


def is_marketing_title(name: str) -> bool:
    """Flag likely agent-marketing copy used as the 'project name'.

    PropertyGuru's card title is normally the project, but some promoted/new
    launch cards use a full marketing sentence. Those rows cannot be joined to
    a rental market reliably and distort project medians, so they are marked
    rather than silently treated as a building.
    """
    text = str(name or "").strip()
    if not text:
        return False
    if len(text) > 70:
        return True
    if text.count("!") >= 2 or "【" in text or "】" in text or "!!" in text:
        return True
    if _MARKETING_PATTERNS.search(text):
        return True
    letters = [ch for ch in text if ch.isalpha()]
    if len(letters) >= 16 and sum(ch.isupper() for ch in letters) / len(letters) > 0.75:
        return True
    return False


__all__ = [
    "PROPERTY_TYPE_CODES",
    "PROPERTY_TYPE_LABELS",
    "ALLOWED_PROPERTY_TYPES",
    "DEFAULT_MAINTENANCE_PSF",
    "current_year",
    "area_key",
    "build_search_url",
    "extract_next_data",
    "extract_page_payload",
    "page_listings",
    "page_result_count",
    "flatten_features",
    "parse_listing_features",
    "parse_area_text",
    "parse_bedroom_text",
    "parse_build_year_from_badges",
    "parse_price_details",
    "parse_price",
    "listing_type_code",
    "normalize_state",
    "state_matches",
    "normalize_project_name",
    "project_matches",
    "is_marketing_title",
]
