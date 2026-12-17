#!/usr/bin/env python3
"""Stable, configurable property segments (v3.1).

A segment is a combination of canonical project, bedroom count, layout type,
property type and a fixed built-up-area band.  Fixed bands (instead of
overlapping rolling windows) keep historical segment identity stable.
"""

from __future__ import annotations

import math
from typing import Any, Mapping

# Half-open continuous bands [lower, upper).  The final open band is None.
DEFAULT_SIZE_BANDS = (
    (0, 500),
    (500, 750),
    (750, 1000),
    (1000, 1300),
    (1300, 1600),
    (1600, 2000),
    (2000, 2500),
    (2500, 3000),
    (3000, 4000),
    (4000, None),
)


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def validate_size_bands(bands: list[tuple[float, float | None]]) -> None:
    """Reject gaps, overlaps, non-finite bounds and non-ascending bands."""
    if not bands:
        raise ValueError("size bands must not be empty")
    previous_upper: float | None = None
    for index, (lower, upper) in enumerate(bands):
        lower_value = _num(lower)
        if lower_value is None:
            raise ValueError(f"size band {index} lower bound must be finite")
        if upper is not None:
            upper_value = _num(upper)
            if upper_value is None:
                raise ValueError(f"size band {index} upper bound must be finite")
            if upper_value <= lower_value:
                raise ValueError(
                    f"size band {index} upper bound must exceed its lower bound"
                )
        else:
            upper_value = None
        if index == 0:
            if lower_value != 0:
                raise ValueError("first size band must start at 0")
        else:
            if previous_upper is None:
                raise ValueError("only the final size band may have an open upper bound")
            if lower_value != previous_upper:
                kind = "gap" if lower_value > previous_upper else "overlap"
                raise ValueError(
                    f"size band {index} creates a {kind} with the previous band"
                )
        if upper_value is None and index != len(bands) - 1:
            raise ValueError("only the final size band may have an open upper bound")
        previous_upper = upper_value


def size_bands(config: Mapping[str, Any]) -> list[tuple[float, float | None]]:
    cfg = (
        config.get("project_ranking", {}).get("segments", {}).get("size_bands")
        or config.get("market_reference", {}).get("size_bands")
    )
    if not cfg:
        return list(DEFAULT_SIZE_BANDS)
    out: list[tuple[float, float | None]] = []
    for band in cfg:
        if isinstance(band, (list, tuple)) and len(band) == 2:
            lower = band[0]
            upper = band[1]
            if upper is None:
                out.append((float(lower), None))
            else:
                out.append((float(lower), float(upper)))
    if not out:
        out = [(float(lower), None if upper is None else float(upper))
               for lower, upper in DEFAULT_SIZE_BANDS]
    validate_size_bands(out)
    return out


def size_band(area_sqft: Any, config: Mapping[str, Any]) -> str:
    area = _num(area_sqft)
    if area is None or area <= 0:
        return "unknown"
    for lower, upper in size_bands(config):
        if area >= lower and (upper is None or area < upper):
            return f"{lower:g}-{upper:g}" if upper is not None else f"{lower:g}+"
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
    bedrooms = None
    bedrooms_valid = False
    if beds is not None and beds >= 0 and float(beds).is_integer():
        bedrooms = int(beds)
        bedrooms_valid = True
    area = _num(row.get("area_sqft"))
    area_valid = bool(area is not None and area > 0)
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
        "valid": bool(bedrooms_valid and area_valid),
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
