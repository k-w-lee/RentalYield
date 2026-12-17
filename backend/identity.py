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


def canonical_project_id(
    project_name: str, state: str, *, source_project_id: Any = None,
) -> str:
    """Stable, conservative ID preserving phase/tower/location words.

    Example: ``selangor::maya-bay-residences-gamuda-cove`` and
    ``kuala-lumpur::the-sentral-residences``. No trailing location suffix is
    stripped, no phase/tower/block number is removed. The state prefix keeps
    same-named projects in KL and Selangor apart.
    """
    if source_project_id not in (None, ""):
        source_slug = _conservative_slug(str(source_project_id))
        if source_slug:
            return f"source::{source_slug}"
    state_part = _conservative_slug(state) or "unknown"
    project_part = _conservative_slug(project_name) or "unknown"
    return f"{state_part}::{project_part}"


def geographic_state(listing: dict[str, Any]) -> str:
    """Return the listing-row geographic state, never an area search scope.

    Newly scraped rows retain the portal's own ``listing_region``.  That is
    stronger geographic evidence than the configured search area's ``state``
    (a keyword area such as "Sunway Spk" can be configured under KL while its
    results are Selangor listings).  Legacy rows have no listing_region and
    fall back to their state.
    """
    region = str(listing.get("listing_region") or "").strip()
    return region or str(listing.get("state") or "").strip()


def _geo_key(text: str) -> str:
    return re.sub(r"[^a-z]", "", str(text or "").lower())


def conservative_source_aliases(
    rows: list[dict[str, Any]],
    *,
    known_project_ids: Any = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Return auditable source-ID -> name/geography canonical ID aliases.

    Legacy rows are keyed by state/project name, while the v3.1.1 parser
    prefers a portal development ID (``source::<id>``).  That created two
    canonical project IDs for the same development and split rental
    compatibility.  This migration maps a source-ID group to the legacy
    name/geography ID only when all of the following are supported by rows:

    * one source project ID and one canonical source-ID group;
    * one exact project name for that source ID;
    * one geographic identity (portal ``listing_region`` first, otherwise
      the state-qualified search state);
    * the derived target is unique across all source-ID groups (one-to-one).

    Display-name equality alone is never sufficient: the source-ID group
    must be internally consistent and its geography is part of the target.
    Rows with mixed names/geographies stay on their source-ID identity for
    manual review.  The function mutates matching rows and returns the
    mapping plus an audit list.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        source_id = str(row.get("source_project_id") or "").strip()
        canonical = str(row.get("canonical_project_id") or "")
        if source_id and canonical.startswith("source::"):
            groups.setdefault(source_id, []).append(row)

    known = set(str(item) for item in (known_project_ids or ()))
    proposed: dict[str, dict[str, Any]] = {}
    for source_id, group in groups.items():
        source_ids = {
            str(row.get("canonical_project_id") or "")
            for row in group
        }
        names = {
            str(row.get("project_name") or "").strip()
            for row in group
            if str(row.get("project_name") or "").strip()
        }
        geographies = {
            geographic_state(row)
            for row in group
            if str(geographic_state(row) or "").strip()
        }
        audit = {
            "source_project_id": source_id,
            "source_canonical_id": sorted(source_ids)[0] if source_ids else "",
            "project_names": "; ".join(sorted(names)),
            "geographic_identities": "; ".join(sorted(geographies)),
            "row_count": len(group),
            "sample_listing_ids": "; ".join(
                str(row.get("listing_id") or "")
                for row in group[:5]
            ),
            "resolved_project_id": "",
            "decision": "SKIPPED_AMBIGUOUS",
            "reason": "",
            "rent_association_count": 0,
            "rent_associations": "",
        }
        if len(source_ids) != 1:
            audit["reason"] = "multiple_source_canonical_ids"
            proposed[source_id] = audit
            continue
        if len(names) != 1:
            audit["reason"] = "multiple_project_names_for_source_id"
            proposed[source_id] = audit
            continue
        if len(geographies) != 1:
            audit["reason"] = "multiple_geographies_for_source_id"
            proposed[source_id] = audit
            continue
        name = next(iter(names))
        geography = next(iter(geographies))
        target = canonical_project_id(name, geography)
        if target.startswith("unknown::") or target.endswith("::unknown"):
            audit["reason"] = "incomplete_geographic_identity"
            proposed[source_id] = audit
            continue
        if target == audit["source_canonical_id"]:
            audit["reason"] = "already_name_geography_canonical"
            proposed[source_id] = audit
            continue
        audit["resolved_project_id"] = target
        audit["decision"] = "PROPOSED"
        audit["reason"] = "single_name_single_geography_source_group"
        if known:
            associations = {
                project_id for project_id in known
                if project_id == target
            }
            audit["rent_association_count"] = len(associations)
            audit["rent_associations"] = "; ".join(sorted(associations))
        proposed[source_id] = audit

    # The alias must be one-to-one.  If two independent source IDs derive the
    # same name/geography target, neither is safe and both remain ambiguous.
    targets: dict[str, list[str]] = {}
    for source_id, audit in proposed.items():
        if audit["decision"] == "PROPOSED":
            targets.setdefault(audit["resolved_project_id"], []).append(source_id)
    for target, source_ids in targets.items():
        if len(source_ids) > 1:
            for source_id in source_ids:
                proposed[source_id]["decision"] = "SKIPPED_AMBIGUOUS"
                proposed[source_id]["reason"] = "multiple_source_ids_share_target"

    mapping: dict[str, str] = {}
    for source_id, audit in proposed.items():
        if audit["decision"] != "PROPOSED":
            continue
        source_canonical = audit["source_canonical_id"]
        target = audit["resolved_project_id"]
        mapping[source_canonical] = target
        for row in groups[source_id]:
            row["_identity_original_canonical_id"] = row.get("canonical_project_id")
            row["_identity_alias_applied"] = True
            row["_identity_alias_reason"] = audit["reason"]
            row["canonical_project_id"] = target

    audits = []
    for source_id in sorted(proposed):
        audit = proposed[source_id]
        if audit["decision"] == "PROPOSED":
            audit["decision"] = "APPLIED"
        audits.append(audit)
    return mapping, audits


def project_identity(listing: dict[str, Any]) -> dict[str, Any]:
    """Return the conservative canonical project identity and its status.

    Stable source project/development IDs are preferred.  Otherwise the
    state/district/project/phase/tower composite is used.  A caller that has
    detected multiple incompatible project matches must set
    ``project_identity_ambiguous``; the listing is then excluded from
    qualified statistics until the ambiguity is resolved.
    """
    if listing.get("project_identity_ambiguous"):
        return {
            "canonical_project_id": str(listing.get("canonical_project_id") or ""),
            "status": "AMBIGUOUS",
            "reason": "listing_matches_multiple_incompatible_projects",
        }
    source_id = (
        listing.get("source_project_id") or listing.get("development_id")
        or listing.get("property_id")
    )
    project_name = listing.get("project_name", "")
    state = geographic_state(listing)
    project_id = canonical_project_id(
        project_name, state, source_project_id=source_id,
    )
    if not str(project_name or "").strip():
        return {
            "canonical_project_id": project_id,
            "status": "INVALID",
            "reason": "missing_project_name",
        }
    if not source_id and not str(state or "").strip():
        return {
            "canonical_project_id": project_id,
            "status": "UNRESOLVED",
            "reason": "missing_state_or_geographic_identity",
        }
    return {
        "canonical_project_id": project_id,
        "status": "SUPPORTED",
        "reason": "source_id" if source_id else "state_qualified_name",
    }


def possible_duplicate_key(listing: dict[str, Any]) -> str:
    """Conservative *possible*-duplicate cluster key.

    This is deliberately only a review grouping.  Distinct physical units
    with the same price/bedrooms/area are not merged.  A reliable unit token
    or photo hash, when present, is the strongest available signal; agent and
    description similarity are never sufficient on their own.
    """
    unit = str(listing.get("unit_token") or "").strip().lower()
    photo = str(listing.get("photo_hash") or "").strip().lower()
    if unit:
        raw = "|".join((
            "unit", str(listing.get("canonical_project_id") or ""),
            str(listing.get("tower") or "").lower(), unit,
        ))
    elif photo:
        raw = "|".join((
            "photo", str(listing.get("canonical_project_id") or ""), photo,
        ))
    else:
        return ""
    return "duplicate-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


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
    "geographic_state",
    "conservative_source_aliases",
    "project_identity",
    "possible_duplicate_key",
    "unit_fingerprint",
    "canonical_unit_id",
    "extract_unit_token",
    "project_and_unit_ids",
]
