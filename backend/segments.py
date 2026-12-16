#!/usr/bin/env python3
"""Stable, configurable property segments (v3.1).

A segment is a combination of canonical project, bedroom count, layout type,
property type and a fixed built-up-area band.  Fixed bands (instead of
overlapping rolling windows) keep historical segment identity stable.
"""

from __future__ import annotations

from typing import Any, Mapping

DEFAULT_SIZE_BANDS = (
    (0, 499),
    (500, 749),
    (750, 999),
    (1000, 1299),
    (1300, 1599),
    (1600, 1999),
    (2000, 2499),
    (2500, 2999),
    (3000, 3999),
    (4000, 10**9),
)


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def size_bands(config: Mapping[str, Any]) -> list[tuple[int, int]]:
    cfg = (
        config.get("project_ranking", {}).get("segments", {}).get("size_bands")
        or config.get("market_reference", {}).get("size_bands")
    )
    if not cfg:
        return list(DEFAULT_SIZE_BANDS)
    out: list[tuple[int, int]] = []
    for band in cfg:
        if isinstance(band, (list, tuple)) and len(band) == 2:
            out.append((int(band[0]), int(band[1])))
    return out or list(DEFAULT_SIZE_BANDS)


def size_band(area_sqft: Any, config: Mapping[str, Any]) -> str:
    area = _num(area_sqft)
    if area is None or area <= 0:
        return "unknown"
    for lower, upper in size_bands(config):
        if lower <= area <= upper:
            return f"{lower}-{upper}" if upper < 10**8 else f"{lower}+"
    return "unknown"


def layout_type(row: Mapping[str, Any]) -> str:
    value = str(row.get("layout_type") or "").strip().lower()
    if value:
        return value
    title = " ".join(
        str(row.get(key) or "") for key in (
            "listing_title", "listing_headline", "listing_description", "project_name"
        )
    ).lower()
    for token, label in (
        ("dual key", "dual_key"), ("dual-key", "dual_key"),
        ("duplex", "duplex"), ("penthouse", "penthouse"),
        ("soho", "soho"), ("studio", "studio"),
    ):
        if token in title:
            return label
    bedrooms = _num(row.get("bedrooms"))
    if bedrooms == 0:
        return "studio"
    return "standard"


def property_class(row: Mapping[str, Any]) -> str:
    value = str(row.get("property_type") or "").strip().lower()
    if "service" in value or "serviced" in value:
        return "serviced"
    if "condo" in value:
        return "condo"
    if "apartment" in value:
        return "apartment"
    if "flat" in value:
        return "flat"
    if not value:
        return "unknown"
    return value.replace(" ", "_")


def segment_definition(row: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
    beds = _num(row.get("bedrooms"))
    bedrooms = None if beds is None else int(beds)
    layout = layout_type(row)
    pclass = property_class(row)
    band = size_band(row.get("area_sqft"), config)
    project_id = str(row.get("canonical_project_id") or "")
    key = "|".join((
        project_id, "br-" + ("unknown" if bedrooms is None else str(bedrooms)),
        "layout-" + layout, "type-" + pclass, "size-" + band,
    ))
    label_parts = []
    if bedrooms is not None:
        label_parts.append("Studio" if bedrooms == 0 else f"{bedrooms}BR")
    if layout not in {"standard", "studio"}:
        label_parts.append(layout.replace("_", " ").title())
    label_parts.append(f"{band} sqft" if band != "unknown" else "size unknown")
    return {
        "segment_key": key,
        "bedrooms": bedrooms,
        "layout_type": layout,
        "property_class": pclass,
        "size_band": band,
        "segment_label": " · ".join(label_parts),
    }


def segment_key(row: Mapping[str, Any], config: Mapping[str, Any]) -> str:
    return segment_definition(row, config)["segment_key"]


__all__ = [
    "DEFAULT_SIZE_BANDS",
    "size_bands",
    "size_band",
    "layout_type",
    "property_class",
    "segment_definition",
    "segment_key",
]
