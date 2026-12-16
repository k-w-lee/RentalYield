#!/usr/bin/env python3
"""Conservative canonical project/unit identifiers for v3.

The v2 display/rent matcher deliberately ignored an "@ location" suffix to
catch aliases such as "Casa Green" vs "Casa Green @ Bukit Jalil". Historical
identity must be stricter: phases, towers, blocks, and geographic suffixes are
part of the identity and must never be merged just because the leading words
are the same.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any


def _conservative_slug(text: str) -> str:
    text = str(text or "").lower().strip()
    text = text.replace("&", " and ")
    text = re.sub(r"[\W_]+", "-", text)
    return re.sub(r"-+", "-", text).strip("-")


def canonical_project_id(project_name: str, state: str) -> str:
    """Stable, conservative ID preserving phase/tower/location words.

    Example: ``selangor::maya-bay-residences-gamuda-cove`` and
    ``kuala-lumpur::the-sentral-residences``. No trailing location suffix is
    stripped, no phase/tower/block number is removed. The state prefix keeps
    same-named projects in KL and Selangor apart.
    """
    state_part = _conservative_slug(state) or "unknown"
    project_part = _conservative_slug(project_name) or "unknown"
    return f"{state_part}::{project_part}"


def unit_fingerprint(
    canonical_project_id_value: str,
    bedrooms: int | None,
    bathrooms: int | None,
    area_sqft: float | None,
    price: float | None,
) -> str:
    """Conservative unit fingerprint.

    Conservative means merging only when the project, bedroom/bathroom count,
    built-up area and asking-price bucket all agree. This catches the common
    agent-repost case without merging neighbouring identical units at
    different prices.
    """
    bed = "na" if bedrooms is None else str(int(bedrooms))
    bath = "na" if bathrooms is None else str(int(bathrooms))
    area = "na" if not area_sqft else f"{round(float(area_sqft))}"
    # Price bucket of RM1,000 absorbs rounding / minor repricing.
    price_bucket = "na" if not price else str(int(round(float(price) / 1000.0)))
    raw = "|".join((canonical_project_id_value, bed, bath, area, price_bucket))
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return f"unit-{digest}"


_UNIT_TOKEN = re.compile(
    r"(?i)\b(?:unit|no\.?|apt\.?|apartment)\s*(?:no\.?\s*)?"
    r"([a-z]{0,3}[-/]?\d{1,4}(?:[-/][a-z0-9]{1,6}){0,3})\b"
)


def extract_unit_token(*texts: Any) -> str:
    """Extract an explicit unit/apt token when one is actually present.

    No generic numeric patterns are used (they collide with roads, prices and
    phone numbers). If there is no explicit unit marker, the unit identity
    falls back to the listing ID rather than merging every same-sized,
    same-priced unit in a project.
    """
    for text in texts:
        if not text:
            continue
        match = _UNIT_TOKEN.search(str(text))
        if match:
            return re.sub(r"[^a-z0-9]+", "", match.group(1).lower())
    return ""


def canonical_unit_id(
    canonical_project_id_value: str,
    bedrooms: int | None,
    bathrooms: int | None,
    area_sqft: float | None,
    price: float | None,
    *,
    listing_id: Any = None,
    unit_token: str | None = None,
) -> str:
    if unit_token:
        raw = f"{canonical_project_id_value}|unit:{str(unit_token).lower()}"
        return "unit-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    if listing_id is not None:
        raw = f"{canonical_project_id_value}|listing:{listing_id}"
        return "unit-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return unit_fingerprint(
        canonical_project_id_value, bedrooms, bathrooms, area_sqft, price,
    )


def project_and_unit_ids(listing: dict[str, Any]) -> tuple[str, str]:
    project_id = canonical_project_id(
        listing.get("project_name", ""), listing.get("state", ""),
    )
    unit_id = canonical_unit_id(
        project_id,
        listing.get("bedrooms"),
        listing.get("bathrooms"),
        listing.get("area_sqft"),
        listing.get("price"),
        listing_id=listing.get("listing_id"),
        unit_token=listing.get("unit_token"),
    )
    return project_id, unit_id


__all__ = [
    "canonical_project_id",
    "unit_fingerprint",
    "canonical_unit_id",
    "extract_unit_token",
    "project_and_unit_ids",
]
