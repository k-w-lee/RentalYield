#!/usr/bin/env python3
"""Independent comparable-price reference engine (v3.1).

The reference population is built independently of investment scores.  It
follows the PRD hierarchy:

A. same-project same-segment transactions (when such source data exists);
B. fresh compatible same-project whole-unit asking prices (minimum five
   independent units);
C. comparable nearby projects (minimum ten units across at least three
   projects);
D. previously qualified snapshots (historical context only);
E. insufficient evidence.

Asking-price references are always labelled asking prices.  No transaction or
valuation is fabricated.  Small samples remain visible and can trigger a
material-review warning, but they do not produce a confirmed-fraud verdict.
"""

from __future__ import annotations

import statistics
from collections import Counter
from functools import lru_cache
import re
import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

import evidence
import price_semantics as ps
import segments

log = logging.getLogger(__name__)

MAX_EXTERNAL_PROJECTS_SCAN = 4000
DEFAULT_AREA_BAND_PCT = 20.0
DEFAULT_INDICATIVE_AREA_BAND_PCT = 30.0

_REFERENCE_EXCLUDE_TEXT = re.compile(
    r"(?i)\b(?:bank\s+auction|bank\s+lelong|lelong|auction|foreclos(?:ure|ed)|"
    r"reserve\s+price|power\s+of\s+sale|room\s+for\s+rent|bilik\s+sewa|"
    r"partial\s+ownership|half\s+share)\b|拍卖|法拍|银行拍卖|房间出租|部分产权"
)


@lru_cache(maxsize=65536)
def _reference_text_excluded_text(text: str) -> bool:
    """Text-only pure classifier; memoized because reference scans are quadratic."""
    filtered = re.sub(
        r"(?i)\bnot\s+(?:an?\s+)?auction\b|\bbukan\s+lelong\b|不是拍卖|非拍卖",
        " ", text,
    )
    return bool(_REFERENCE_EXCLUDE_TEXT.search(filtered))


def _reference_text_excluded(row: Mapping[str, Any]) -> bool:
    text = " ".join(str(row.get(key) or "") for key in (
        "listing_title", "project_name", "listing_headline",
        "listing_description", "listing_meta_json",
    ))
    return _reference_text_excluded_text(text)


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


def _listing_sort_key(row: Mapping[str, Any]) -> tuple[int, str]:
    raw = str(row.get("listing_id") or "")
    try:
        return (0, f"{int(raw):020d}")
    except ValueError:
        return (1, raw)


def _recency_key(row: Mapping[str, Any]) -> float:
    parsed = evidence.parse_time(
        row.get("detail_fetched_at") or row.get("sale_scraped_at")
        or row.get("source_observed_at")
    )
    return parsed.timestamp() if parsed else 0.0


def _semantic(row: Mapping[str, Any]) -> str:
    return ps.semantic_status_for_row(row)


def _is_fresh(row: Mapping[str, Any], config: Mapping[str, Any], now: datetime | None) -> bool:
    dq = config.get("data_quality", {})
    max_age = float(dq.get("max_sale_age_days", 30))
    observed = evidence.effective_sale_observation(row, config, now=now)
    age = evidence.age_days(observed, now=now)
    return age is not None and age <= max_age


def _reference_candidate_ok(
    row: Mapping[str, Any], config: Mapping[str, Any], now: datetime | None,
) -> bool:
    if row.get("_reference_excluded"):
        return False
    if row.get("_hard_flags"):
        return False
    if _reference_text_excluded(row):
        return False
    if _semantic(row) != ps.SUPPORTED:
        return False
    # Explicit geographic identity is mandatory, not merely "not invalid".
    if evidence._identity_status(row) != evidence.SUPPORTED:
        return False
    if str(row.get("transaction_type") or "").upper() not in {"SUBSALE", "NEW_LAUNCH"}:
        return False
    if str(row.get("currency") or "MYR").upper() != ps.DEFAULT_CURRENCY:
        return False
    if str(row.get("area_unit_status") or "").lower() not in {"sqft", "sqm_converted"}:
        return False
    if row.get("unit_price_conflict") or row.get("_unit_price_conflict"):
        return False
    if row.get("reference_conflict"):
        return False
    price = _num(row.get("price"))
    area = _num(row.get("area_sqft"))
    if price is None or price <= 0 or area is None or area <= 0:
        return False
    if not _is_fresh(row, config, now):
        return False
    if str(row.get("verification_freshness_status") or "").upper() in {
        evidence.INACTIVE, evidence.CHECK_FAILED, evidence.PRICE_CHANGED,
    }:
        return False
    return True


def _reference_source_class(
    row: Mapping[str, Any], config: Mapping[str, Any], now: datetime | None,
) -> str:
    """Classify one observation's role in a reference population.

    Acquisition rows passed through the RM100k-1m budget filter; dedicated
    reference rows came from a separate unrestricted search purpose; a
    transaction would be an actual recorded sale (none exist in this
    snapshot); stale legacy asking observations are historical context only.
    """
    if str(row.get("reference_source_type") or row.get("source_type") or "").lower() == "transaction":
        return "transaction"
    if row.get("_reference_only") or str(row.get("search_purpose") or "").lower() in {
        "market_reference", "reference",
    }:
        return "dedicated_unrestricted_asking"
    observed = evidence.effective_sale_observation(row, config, now=now)
    age = evidence.age_days(observed, now=now)
    max_age = float(config.get("data_quality", {}).get("max_sale_age_days", 30))
    if age is not None and age > max_age:
        return "historical_asking"
    if str(row.get("search_purpose") or "").lower() == "acquisition" or not row.get("search_purpose"):
        return "acquisition_budget_filtered"
    return "other_asking"


def _reference_source_metadata(
    comp_ids: list[str], pool_by_id: Mapping[str, Mapping[str, Any]],
    config: Mapping[str, Any], now: datetime | None,
) -> dict[str, Any]:
    """Summarise the source population and observation ages of comparable IDs."""
    counts: Counter[str] = Counter()
    purposes: Counter[str] = Counter()
    ages: list[float] = []
    outside_budget = 0
    observed_times: list[str] = []
    try:
        min_price = float(config.get("scraper", {}).get("min_price", 100_000))
        max_price = float(config.get("scraper", {}).get("max_price", 1_000_000))
    except (TypeError, ValueError):
        min_price, max_price = 100_000.0, 1_000_000.0
    for listing_id in comp_ids:
        candidate = pool_by_id.get(str(listing_id))
        if not candidate:
            continue
        counts[_reference_source_class(candidate, config, now)] += 1
        purposes[str(candidate.get("search_purpose") or "(legacy; absent)")] += 1
        observed = evidence.effective_sale_observation(candidate, config, now=now)
        age = evidence.age_days(observed, now=now)
        if age is not None:
            ages.append(age)
        if observed:
            observed_times.append(str(observed))
        price = _num(candidate.get("price"))
        if price is not None and not (min_price <= price <= max_price):
            outside_budget += 1
    if counts.get("transaction"):
        population = "TRANSACTION"
    elif counts.get("dedicated_unrestricted_asking"):
        population = (
            "DEDICATED_UNRESTRICTED_ASKING"
            if set(counts) == {"dedicated_unrestricted_asking"}
            else "MIXED_DEDICATED_AND_ACQUISITION"
        )
    elif counts.get("acquisition_budget_filtered") and counts.get("historical_asking"):
        population = "MIXED_ACQUISITION_AND_HISTORICAL"
    elif counts.get("acquisition_budget_filtered"):
        population = "ACQUISITION_BUDGET_FILTERED_ONLY"
    elif counts.get("historical_asking"):
        population = "HISTORICAL_ASKING_ONLY"
    elif counts.get("other_asking"):
        population = "OTHER_ASKING"
    else:
        population = "NONE"
    return {
        "reference_source_population": population,
        "reference_source_counts": dict(sorted(counts.items())),
        "reference_source_search_purposes": dict(sorted(purposes.items())),
        "reference_source_acquisition_count": counts.get("acquisition_budget_filtered", 0),
        "reference_source_dedicated_count": counts.get("dedicated_unrestricted_asking", 0),
        "reference_source_transaction_count": counts.get("transaction", 0),
        "reference_source_historical_count": counts.get("historical_asking", 0),
        "reference_source_outside_acquisition_budget_count": outside_budget,
        "reference_source_unrestricted_coverage": bool(
            counts.get("dedicated_unrestricted_asking") or counts.get("transaction")
        ),
        "reference_source_observation_age_min_days": round(min(ages), 2) if ages else None,
        "reference_source_observation_age_max_days": round(max(ages), 2) if ages else None,
        "reference_source_observation_oldest_at": min(observed_times) if observed_times else "",
        "reference_source_observation_newest_at": max(observed_times) if observed_times else "",
        "reference_source_budget_filter_status": (
            "UNRESTRICTED_REFERENCE_POPULATION"
            if counts.get("dedicated_unrestricted_asking") or counts.get("transaction")
            else "ACQUISITION_BUDGET_FILTERED_ONLY"
            if counts.get("acquisition_budget_filtered")
            else "HISTORICAL_ASKING_UNVERIFIED"
            if counts.get("historical_asking")
            else "NONE"
        ),
        "reference_source_note": (
            "Asking-price corroboration only; not a transaction or verified valuation."
        ),
    }


def _price_disagreement_threshold(price: float, config: Mapping[str, Any]) -> float:
    dq = config.get("data_quality", {})
    return max(
        float(dq.get("price_disagreement_min_rm", 1000.0)),
        float(dq.get("price_disagreement_pct", 1.0)) / 100.0 * price,
    )


def _choose_representative(
    group: list[dict[str, Any]], config: Mapping[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Choose a duplicate-group representative by evidence quality/recency.

    Never by investment score, lowest price or highest price.  Returns
    ``(representative, price_conflict)``.
    """
    ordered = sorted(group, key=lambda row: (
        0 if _semantic(row) == ps.SUPPORTED else 1,
        0 if not row.get("_hard_flags") else 1,
        -evidence.EVIDENCE_LEVEL_ORDER.get(evidence.evidence_level(row), 0),
        -_recency_key(row),
        _listing_sort_key(row),
    ))
    representative = ordered[0]
    # Conflicting prices matter when equally credible (same evidence level)
    # advertisements are observed at essentially the same time.  A later
    # genuine price reduction is handled by recency, not labelled fraud.
    supported = [
        row for row in ordered
        if _semantic(row) == ps.SUPPORTED and _num(row.get("price")) is not None
    ]
    conflict = False
    if len(supported) >= 2:
        top_level = evidence.evidence_level(supported[0])
        equally_credible = [
            row for row in supported if evidence.evidence_level(row) == top_level
        ]
        if len(equally_credible) >= 2:
            times = [
                evidence.parse_time(row.get("sale_scraped_at"))
                for row in equally_credible
            ]
            times = [t for t in times if t]
            same_time = bool(
                times and (max(times) - min(times)).total_seconds() <= 86400
            )
            if same_time:
                prices = [float(_num(row.get("price")) or 0.0) for row in equally_credible]
                spread = max(prices) - min(prices)
                if spread > _price_disagreement_threshold(statistics.median(prices), config):
                    conflict = True
    return representative, conflict


def build_unit_representatives(
    rows: Iterable[dict[str, Any]], config: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Return one representative per canonical unit plus the raw unit groups."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        unit = str(row.get("canonical_unit_id") or row.get("listing_id") or "")
        if not unit:
            continue
        groups.setdefault(unit, []).append(row)
    reps: list[dict[str, Any]] = []
    for unit in sorted(groups):
        representative, conflict = _choose_representative(groups[unit], config)
        rep = dict(representative)
        rep["_unit_price_conflict"] = conflict
        rep["_duplicate_ad_count"] = len(groups[unit])
        rep["_duplicate_listing_ids"] = [
            str(item.get("listing_id")) for item in sorted(groups[unit], key=_listing_sort_key)
        ]
        reps.append(rep)
    return reps, groups


def _median_psf(rows: Iterable[Mapping[str, Any]]) -> float | None:
    values = []
    for row in rows:
        price = _num(row.get("price"))
        area = _num(row.get("area_sqft"))
        if price and price > 0 and area and area > 0:
            values.append(price / area)
    return statistics.median(values) if values else None


def _project_external_index(
    reps: list[dict[str, Any]],
) -> dict[tuple[str, int | None, str], list[dict[str, Any]]]:
    index: dict[tuple[str, int | None, str], list[dict[str, Any]]] = {}
    for rep in reps:
        beds = _num(rep.get("bedrooms"))
        key = (
            str(rep.get("state") or "").strip().lower(),
            None if beds is None else int(beds),
            segments.property_class(rep),
        )
        index.setdefault(key, []).append(rep)
    return index


def _external_compatible(
    subject: Mapping[str, Any], candidate: Mapping[str, Any], config: Mapping[str, Any],
) -> bool:
    if candidate.get("canonical_project_id") == subject.get("canonical_project_id"):
        return False
    subject_area = _num(subject.get("area_sqft"))
    candidate_area = _num(candidate.get("area_sqft"))
    if not subject_area or not candidate_area:
        return False
    tol = float(
        config.get("rent_matching", {}).get("indicative_area_tolerance_pct", 30.0)
    ) / 100.0
    if abs(candidate_area - subject_area) > max(1.0, subject_area * tol):
        return False
    subject_class = segments.property_class(subject)
    candidate_class = segments.property_class(candidate)
    if subject_class != "unknown" and candidate_class != "unknown" and subject_class != candidate_class:
        return False
    subject_tenure = str(subject.get("tenure") or "").strip().lower()
    candidate_tenure = str(candidate.get("tenure") or "").strip().lower()
    if subject_tenure and candidate_tenure and subject_tenure != candidate_tenure:
        return False
    subject_year = _num(subject.get("build_year"))
    candidate_year = _num(candidate.get("build_year"))
    if subject_year and candidate_year and abs(subject_year - candidate_year) > 10:
        return False
    return True


def _external_pool(
    subject: Mapping[str, Any],
    index: Mapping[tuple[str, int | None, str], list[dict[str, Any]]],
    config: Mapping[str, Any],
    now: datetime | None,
) -> list[dict[str, Any]]:
    beds = _num(subject.get("bedrooms"))
    key = (
        str(subject.get("state") or "").strip().lower(),
        None if beds is None else int(beds),
        segments.property_class(subject),
    )
    candidates = index.get(key, [])
    pool = []
    for candidate in candidates:
        if candidate.get("canonical_unit_id") == subject.get("canonical_unit_id"):
            continue
        if not _reference_candidate_ok(candidate, config, now):
            continue
        if candidate.get("_unit_price_conflict"):
            continue
        if not _external_compatible(subject, candidate, config):
            continue
        pool.append(candidate)
    return pool


def _same_project_pool(
    subject: Mapping[str, Any],
    project_index: Mapping[str, list[dict[str, Any]]],
    config: Mapping[str, Any],
    now: datetime | None,
) -> tuple[list[dict[str, Any]], list[str], dict[str, int]]:
    """Return retained same-project comps, excluded IDs and exclusion reasons."""
    project_id = str(subject.get("canonical_project_id") or "")
    subject_unit = subject.get("canonical_unit_id")
    subject_beds = _num(subject.get("bedrooms"))
    subject_area = _num(subject.get("area_sqft"))
    area_band = float(config.get("credibility", {}).get("area_band_pct", DEFAULT_AREA_BAND_PCT)) / 100.0
    subject_layout = segments.layout_type(subject)
    subject_class = segments.property_class(subject)
    retained: list[dict[str, Any]] = []
    excluded_ids: list[str] = []
    reasons: Counter[str] = Counter()
    for candidate in sorted(project_index.get(project_id, []), key=_listing_sort_key):
        if candidate.get("canonical_unit_id") == subject_unit:
            continue
        unit_id = str(candidate.get("canonical_unit_id") or candidate.get("listing_id"))
        reason = ""
        if not _reference_candidate_ok(candidate, config, now):
            reason = "reference_ineligible"
        elif candidate.get("_unit_price_conflict"):
            reason = "unit_price_conflict"
        elif subject_beds is None or _num(candidate.get("bedrooms")) is None or int(_num(candidate.get("bedrooms"))) != int(subject_beds):
            reason = "bedroom_mismatch"
        elif (
            subject_layout in {"duplex", "dual_key", "penthouse"}
            or subject_beds is not None and int(subject_beds) >= 4
        ) and segments.layout_type(candidate) != subject_layout:
            reason = "layout_mismatch"
        elif subject_class != "unknown" and segments.property_class(candidate) not in {subject_class, "unknown"}:
            reason = "property_type_mismatch"
        elif not subject_area or not _num(candidate.get("area_sqft")) or abs(
            float(_num(candidate.get("area_sqft"))) - float(subject_area)
        ) > max(1.0, float(subject_area) * area_band):
            reason = "area_outside_band"
        if reason:
            excluded_ids.append(unit_id)
            reasons[reason] += 1
        else:
            retained.append(candidate)
    return retained, excluded_ids, dict(reasons)


def _small_sample_assessment(
    subject: Mapping[str, Any], comps: list[Mapping[str, Any]], config: Mapping[str, Any],
) -> dict[str, Any]:
    subject_psf = None
    price = _num(subject.get("price"))
    area = _num(subject.get("area_sqft"))
    if price and area:
        subject_psf = price / area
    median_psf = _median_psf(comps)
    out = {
        "small_sample_count": len(comps),
        "small_sample_reference_psf": round(median_psf, 4) if median_psf else None,
        "small_sample_reference_price": (
            round(median_psf * float(area), 2) if median_psf and area else None
        ),
        "indicative_anomaly_pct": None,
        "small_sample_review_triggered": False,
    }
    if subject_psf and median_psf and comps:
        anomaly = (median_psf - subject_psf) / median_psf * 100.0
        out["indicative_anomaly_pct"] = round(anomaly, 2)
        threshold = float(
            config.get("market_reference", {}).get("small_sample_review_discount_pct", 35.0)
        )
        # The trigger is for a subject materially below the indicative
        # reference.  An above-market asking price is not a fraud signal.
        out["small_sample_review_triggered"] = bool(anomaly >= threshold)
    return out


def reference_for_subject(
    subject: Mapping[str, Any],
    project_index: Mapping[str, list[dict[str, Any]]],
    external_index: Mapping[tuple[str, int | None, str], list[dict[str, Any]]],
    config: Mapping[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    market = config.get("market_reference", {})
    min_same = int(market.get("min_same_segment_comps", 5))
    min_external = int(market.get("min_external_comps", 10))
    min_external_projects = int(market.get("min_external_projects", 3))
    subject_beds = _num(subject.get("bedrooms"))
    subject_area = _num(subject.get("area_sqft"))
    price = _num(subject.get("price"))
    subject_psf = price / subject_area if price and subject_area else None

    same_comps, excluded_ids, exclusion_reasons = _same_project_pool(
        subject, project_index, config, now,
    )
    same_n = len(same_comps)
    small = (
        _small_sample_assessment(subject, same_comps, config)
        if 0 < same_n < min_same
        else {
            "small_sample_count": same_n,
            "small_sample_reference_psf": None,
            "small_sample_reference_price": None,
            "indicative_anomaly_pct": None,
            "small_sample_review_triggered": False,
        }
    )
    # The hierarchy prefers a sufficient same-project sample, but independent
    # external evidence is always retained for diagnostics and for the
    # stronger-corroboration requirement on material low-price anomalies.
    external_comps = _external_pool(subject, external_index, config, now)
    external_projects = {
        str(item.get("canonical_project_id") or "") for item in external_comps
    }
    external_n = len(external_comps)
    subject_psf_value = subject_psf
    supporting_external = []
    if subject_psf_value and subject_psf_value > 0:
        for candidate in external_comps:
            candidate_price = _num(candidate.get("price"))
            candidate_area = _num(candidate.get("area_sqft"))
            if not candidate_price or not candidate_area:
                continue
            candidate_psf = candidate_price / candidate_area
            if abs(candidate_psf - subject_psf_value) / subject_psf_value <= 0.25:
                supporting_external.append(candidate)
    external_ok = (
        external_n >= min_external and len(external_projects) >= min_external_projects
    )
    result: dict[str, Any] = {
        "reference_basis": "INSUFFICIENT",
        "reference_confidence": "INSUFFICIENT",
        "comparable_count": 0,
        "raw_comparable_count": same_n,
        "retained_comparable_count": same_n,
        "same_project_comparable_count": same_n,
        "external_comparable_count": external_n,
        "external_project_count": len(external_projects),
        "supporting_external_count": len(supporting_external),
        "supporting_external_project_count": len({
            str(item.get("canonical_project_id") or "")
            for item in supporting_external
        }),
        "comparable_psf": None,
        "comparable_price": None,
        "price_anomaly_pct": None,
        "price_band_penalty": 0,
        "comp_unit_ids": [],
        "comp_listing_ids": [],
        "reference_excluded_ids": sorted(excluded_ids),
        "reference_exclusion_reasons": exclusion_reasons,
        "reference_insufficient": True,
        "reference_evidence_kind": "asking_price",
        "transaction_comparable_count": 0,
        "external_expected_psf": None,
        "external_pool_unit_ids": sorted(
            str(item.get("canonical_unit_id") or "") for item in external_comps
        ),
        "external_pool_listing_ids": sorted(
            str(item.get("listing_id") or "") for item in external_comps
        ),
        "subject_psf": round(subject_psf, 4) if subject_psf else None,
    }
    result.update(small)

    if same_n >= min_same:
        median_psf = _median_psf(same_comps)
        result.update({
            "reference_basis": "SAME_PROJECT_ASKING",
            "reference_confidence": "SAME_PROJECT_ASKING",
            "comparable_count": same_n,
            "retained_comparable_count": same_n,
            "comparable_psf": round(median_psf, 4) if median_psf else None,
            "comparable_price": (
                round(median_psf * float(subject_area), 2)
                if median_psf and subject_area else None
            ),
            "comp_unit_ids": sorted(
                str(item.get("canonical_unit_id") or "") for item in same_comps
            ),
            "comp_listing_ids": sorted(
                str(item.get("listing_id") or "") for item in same_comps
            ),
            "reference_insufficient": False,
            "reference_evidence_kind": "asking_price",
        })
    elif external_ok:
        median_psf = _median_psf(external_comps)
        result.update({
            "reference_basis": "NEARBY_PROJECT_ASKING",
            "reference_confidence": "NEARBY_PROJECT_ASKING",
            "comparable_count": external_n,
            "retained_comparable_count": external_n,
            "comparable_psf": round(median_psf, 4) if median_psf else None,
            "comparable_price": (
                round(median_psf * float(subject_area), 2)
                if median_psf and subject_area else None
            ),
            "comp_unit_ids": sorted(
                str(item.get("canonical_unit_id") or "") for item in external_comps
            ),
            "comp_listing_ids": sorted(
                str(item.get("listing_id") or "") for item in external_comps
            ),
            "reference_insufficient": False,
            "reference_evidence_kind": "asking_price",
            "external_expected_psf": round(median_psf, 4) if median_psf else None,
        })
    elif small["small_sample_count"]:
        result["reference_basis"] = "SMALL_SAMPLE_INDICATIVE"
        result["reference_confidence"] = "INSUFFICIENT"
        result["comparable_count"] = small["small_sample_count"]
        result["retained_comparable_count"] = small["small_sample_count"]
        result["comparable_psf"] = small["small_sample_reference_psf"]
        result["comparable_price"] = small["small_sample_reference_price"]
        result["comp_unit_ids"] = sorted(
            str(item.get("canonical_unit_id") or "") for item in same_comps
        )
        result["comp_listing_ids"] = sorted(
            str(item.get("listing_id") or "") for item in same_comps
        )
    else:
        result["reference_basis"] = "REFERENCE_INSUFFICIENT"
        result["reference_confidence"] = "INSUFFICIENT"

    reference_psf = result.get("comparable_psf")
    if subject_psf and reference_psf:
        anomaly = (float(reference_psf) - subject_psf) / float(reference_psf) * 100.0
        result["price_anomaly_pct"] = round(anomaly, 2)
        if same_n >= min_same:
            result["price_band_penalty"] = _band_penalty(
                round(anomaly, 2), config.get("credibility", {}).get("price_anomaly_bands", []),
            )
    # Small-sample triggering independent of the selected reference basis.
    if small.get("small_sample_review_triggered"):
        result["material_review_reasons"] = list(
            result.get("material_review_reasons") or []
        ) + ["small_sample_price_discrepancy"]
    return result


def _band_penalty(anomaly_pct: float, bands: list[dict[str, Any]]) -> int:
    clean = sorted(
        ((float(item.get("min_discount_pct", 0)), int(item.get("penalty", 0)))
         for item in bands),
        reverse=True,
    )
    for minimum, penalty in clean:
        if anomaly_pct >= minimum:
            return penalty
    return 0


def _cluster_diagnostics(
    reps: list[dict[str, Any]],
    external_index: Mapping[tuple[str, int | None, str], list[dict[str, Any]]],
    config: Mapping[str, Any],
    now: datetime | None,
) -> dict[str, dict[str, Any]]:
    """Detect systematically cheap/expensive segments against independent data."""
    market = config.get("market_reference", {})
    low_ratio = float(market.get("low_cluster_reference_ratio", 0.60))
    high_ratio = float(market.get("high_cluster_reference_ratio", 1.75))
    min_external = int(market.get("min_external_comps", 10))
    min_projects = int(market.get("min_external_projects", 3))
    groups: dict[str, list[dict[str, Any]]] = {}
    for rep in reps:
        if not _reference_candidate_ok(rep, config, now):
            continue
        if rep.get("_unit_price_conflict"):
            continue
        groups.setdefault(segments.segment_key(rep, config), []).append(rep)

    result: dict[str, dict[str, Any]] = {}
    for key in sorted(groups):
        group = groups[key]
        if len(group) < 2:
            continue
        median_psf = _median_psf(group)
        if not median_psf:
            continue
        # Construct a pseudo-subject from the segment median for external
        # compatibility checks.
        sample = dict(group[0])
        sample["bedrooms"] = group[0].get("bedrooms")
        sample["area_sqft"] = statistics.median(
            [float(_num(r.get("area_sqft")) or 0) for r in group]
        )
        sample["price"] = median_psf * float(sample["area_sqft"])
        pool = _external_pool(sample, external_index, config, now)
        projects = {str(item.get("canonical_project_id") or "") for item in pool}
        info: dict[str, Any] = {
            "segment_key": key,
            "segment_median_psf": round(median_psf, 4),
            "independent_expected_psf": None,
            "external_count": len(pool),
            "external_projects": len(projects),
            "external_pool_unit_ids": sorted(
                str(item.get("canonical_unit_id") or "") for item in pool
            ),
            "external_pool_listing_ids": sorted(
                str(item.get("listing_id") or "") for item in pool
            ),
            "ratio": None,
            "cluster_review": False,
            "reference_status": "REFERENCE_INSUFFICIENT",
            "cross_bedroom_ratio": None,
        }
        if len(pool) >= min_external and len(projects) >= min_projects:
            expected = statistics.median(
                [
                    float(_num(r.get("price"))) / float(_num(r.get("area_sqft")))
                    for r in pool
                    if _num(r.get("price")) and _num(r.get("area_sqft"))
                ]
            )
            ratio = median_psf / expected
            info.update({
                "independent_expected_psf": round(expected, 4),
                "ratio": round(ratio, 4),
                "reference_status": "INDEPENDENT_REFERENCE_AVAILABLE",
                "cluster_review": bool(ratio < low_ratio or ratio > high_ratio),
            })
        result[key] = info

    # Diagnostic only: cross-bedroom PSF ratio within a project.  Size/layout
    # differences mean this is never a standalone fraud trigger.
    by_project: dict[str, list[dict[str, Any]]] = {}
    for rep in reps:
        if _reference_candidate_ok(rep, config, now):
            by_project.setdefault(str(rep.get("canonical_project_id") or ""), []).append(rep)
    for project_id, rows in by_project.items():
        bedroom_medians: dict[int, float] = {}
        counts: dict[int, int] = {}
        for bed in sorted({_num(r.get("bedrooms")) for r in rows if _num(r.get("bedrooms")) is not None}):
            bed_rows = [r for r in rows if _num(r.get("bedrooms")) is not None and int(_num(r.get("bedrooms"))) == int(bed)]
            if len(bed_rows) >= 2:
                median = _median_psf(bed_rows)
                if median:
                    bedroom_medians[int(bed)] = median
                    counts[int(bed)] = len(bed_rows)
        if len(bedroom_medians) >= 2:
            low = min(bedroom_medians.values())
            high = max(bedroom_medians.values())
            if high > 0:
                ratio = low / high
                if ratio < float(market.get("cross_segment_review_ratio", 0.50)):
                    for key, info in result.items():
                        if str(info.get("segment_key", "")).startswith(project_id + "|"):
                            info["cross_bedroom_ratio"] = round(ratio, 4)
                            info["cross_bedroom_diagnostic"] = True
    return result


def build_reference_evidence(
    rows: list[dict[str, Any]], config: Mapping[str, Any],
    *, now: datetime | None = None,
    reference_rows: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute reference evidence for every unit and annotate rows in-place.

    ``reference_rows`` may contain additional transaction/reference
    observations (source_type='transaction') when available.  No transaction
    records are fabricated; when none are supplied, only asking-price
    references exist.
    """
    all_rows = list(rows)
    pool_rows = list(reference_rows) if reference_rows is not None else all_rows
    pool_by_id: dict[str, dict[str, Any]] = {}
    for item in pool_rows:
        key = str(item.get("listing_id") or "")
        if key:
            pool_by_id[key] = item
    reps, unit_groups = build_unit_representatives(pool_rows, config)
    # Separate transaction rows from asking-price rows.  Transaction references
    # are used only when the configured minimum count is met.
    market = config.get("market_reference", {})
    min_transactions = int(market.get("min_transaction_comps", 3))
    transaction_reps = [
        rep for rep in reps
        if str(rep.get("reference_source_type") or rep.get("source_type") or "")
        .lower() == "transaction"
    ]
    asking_reps = [rep for rep in reps if rep not in transaction_reps]
    # Index only observations that can actually enter a reference population.
    # Indexing every row made the nearby-project scan O(n^2) on large
    # snapshots and could include semantically ineligible advertisements.
    eligible_asking_reps = [
        rep for rep in asking_reps
        if _reference_candidate_ok(rep, config, now)
        and not rep.get("_unit_price_conflict")
    ]
    log.info(
        "reference: %s reps, %s eligible asking refs, %s transaction refs",
        len(reps), len(eligible_asking_reps), len(transaction_reps),
    )

    project_index: dict[str, list[dict[str, Any]]] = {}
    for rep in eligible_asking_reps:
        project_index.setdefault(str(rep.get("canonical_project_id") or ""), []).append(rep)
    external_index = _project_external_index(eligible_asking_reps)
    cluster_info = _cluster_diagnostics(
        eligible_asking_reps, external_index, config, now,
    )

    # Index subject units from all rows (including invalid ones) so audit
    # records can show why they were not used.
    all_reps, all_groups = build_unit_representatives(all_rows, config)
    conflict_units = {
        str(rep.get("canonical_unit_id") or "")
        for rep in all_reps if rep.get("_unit_price_conflict")
    }
    for unit_id, group in all_groups.items():
        if unit_id in conflict_units:
            for row in group:
                row["unit_price_conflict"] = True
                row["_unit_price_conflict"] = True

    reference_by_unit: dict[str, dict[str, Any]] = {}
    for subject in all_reps:
        unit_id = str(subject.get("canonical_unit_id") or subject.get("listing_id") or "")
        ref = reference_for_subject(
            subject, project_index, external_index, config, now,
        )
        asking_snapshot = {
            "reference_basis": ref.get("reference_basis"),
            "comparable_psf": ref.get("comparable_psf"),
            "comparable_count": ref.get("comparable_count"),
            "reference_insufficient": ref.get("reference_insufficient"),
        }
        # Transaction hierarchy: same project/segment/size, recent.
        transaction_comps = []
        if transaction_reps:
            subject_beds = _num(subject.get("bedrooms"))
            subject_area = _num(subject.get("area_sqft"))
            max_age_days = float(market.get("transaction_max_age_days", 365))
            recency_now = now or datetime.now(timezone.utc)
            for candidate in transaction_reps:
                if candidate.get("canonical_project_id") != subject.get("canonical_project_id"):
                    continue
                if _semantic(candidate) != ps.SUPPORTED or candidate.get("_hard_flags"):
                    continue
                if not _reference_candidate_ok(candidate, config, now):
                    continue
                if candidate.get("canonical_unit_id") == subject.get("canonical_unit_id"):
                    continue
                if _num(candidate.get("bedrooms")) is None or subject_beds is None:
                    continue
                if int(_num(candidate.get("bedrooms"))) != int(subject_beds):
                    continue
                area = _num(candidate.get("area_sqft"))
                if not area or not subject_area:
                    continue
                tol = float(config.get("credibility", {}).get("area_band_pct", 20)) / 100.0
                if abs(area - subject_area) > max(1.0, subject_area * tol):
                    continue
                observed = evidence.parse_time(candidate.get("sale_scraped_at"))
                if not observed:
                    # An unknown/missing transaction date cannot establish a
                    # recent-transaction reference.
                    continue
                if (recency_now - observed).days > max_age_days:
                    continue
                transaction_comps.append(candidate)
        if len(transaction_comps) >= min_transactions:
            median_psf = _median_psf(transaction_comps)
            subject_area = _num(subject.get("area_sqft"))
            asking_psf = _num(asking_snapshot.get("comparable_psf"))
            if (
                not asking_snapshot.get("reference_insufficient")
                and asking_psf
                and median_psf
                and abs(asking_psf - median_psf)
                > max(
                    1.0,
                    float(config.get("data_quality", {}).get("price_disagreement_pct", 1.0))
                    / 100.0 * max(asking_psf, median_psf),
                )
            ):
                # Report conflicting evidence separately; the stronger
                # transaction reference remains the primary basis.
                ref["reference_conflict"] = True
                ref["reference_conflict_reason"] = "transaction_vs_asking_disagreement"
                ref["asking_reference_basis"] = asking_snapshot.get("reference_basis")
                ref["asking_comparable_psf"] = asking_psf
                ref["transaction_comparable_psf"] = round(median_psf, 4)
            ref.update({
                "reference_basis": "SAME_PROJECT_TRANSACTION",
                "reference_confidence": "SAME_PROJECT_TRANSACTION",
                "reference_evidence_kind": "transaction",
                "transaction_comparable_count": len(transaction_comps),
                "comparable_count": len(transaction_comps),
                "comparable_psf": round(median_psf, 4) if median_psf else None,
                "comparable_price": (
                    round(median_psf * float(subject_area), 2)
                    if median_psf and subject_area else None
                ),
                "comp_unit_ids": sorted(
                    str(item.get("canonical_unit_id") or "") for item in transaction_comps
                ),
                "comp_listing_ids": sorted(
                    str(item.get("listing_id") or "") for item in transaction_comps
                ),
                "reference_insufficient": False,
            })
            if reference_psf := ref.get("comparable_psf"):
                subject_psf = _num(subject.get("psf")) or (
                    _num(subject.get("price")) / _num(subject.get("area_sqft"))
                    if _num(subject.get("price")) and _num(subject.get("area_sqft")) else None
                )
                if subject_psf:
                    anomaly = (float(reference_psf) - subject_psf) / float(reference_psf) * 100
                    ref["price_anomaly_pct"] = round(anomaly, 2)
                    ref["price_band_penalty"] = _band_penalty(
                        round(anomaly, 2), config.get("credibility", {}).get("price_anomaly_bands", []),
                    )
        # Attach cluster diagnostics for this unit's segment.
        seg = segments.segment_key(subject, config)
        cluster = cluster_info.get(seg)
        if cluster:
            ref["cluster_review"] = bool(cluster.get("cluster_review"))
            ref["cluster_ratio"] = cluster.get("ratio")
            ref["cluster_independent_expected_psf"] = cluster.get("independent_expected_psf")
            ref["cluster_segment_median_psf"] = cluster.get("segment_median_psf")
            ref["reference_status"] = cluster.get("reference_status")
            if cluster.get("cross_bedroom_ratio") is not None:
                ref["cross_bedroom_ratio"] = cluster["cross_bedroom_ratio"]
                ref["cross_bedroom_diagnostic"] = True
            if cluster.get("cluster_review"):
                # Contamination is a review trigger, not a hard fraud verdict.
                reasons = list(ref.get("material_review_reasons") or [])
                reasons.append("cluster_contamination_review")
                ref["material_review_reasons"] = list(dict.fromkeys(reasons))
                # Where an independent reference exists, use it for the
                # anomaly calculation so the contaminated cluster cannot
                # validate itself.  A stronger transaction reference is never
                # replaced by a weaker asking-price cluster benchmark.
                if (
                    cluster.get("independent_expected_psf")
                    and str(ref.get("reference_basis") or "")
                    != "SAME_PROJECT_TRANSACTION"
                ):
                    expected_psf = float(cluster["independent_expected_psf"])
                    subject_psf = _num(subject.get("psf")) or (
                        _num(subject.get("price")) / _num(subject.get("area_sqft"))
                        if _num(subject.get("price")) and _num(subject.get("area_sqft")) else None
                    )
                    area = _num(subject.get("area_sqft"))
                    pool_ids = [
                        str(item) for item in cluster.get("external_pool_unit_ids") or []
                    ]
                    pool_listing_ids = [
                        str(item) for item in cluster.get("external_pool_listing_ids") or []
                    ]
                    ref["reference_basis"] = "NEARBY_PROJECT_ASKING"
                    ref["reference_confidence"] = "CLUSTER_INDEPENDENT_ASKING"
                    ref["reference_evidence_kind"] = "asking_price"
                    ref["external_expected_psf"] = round(expected_psf, 4)
                    ref["comparable_count"] = int(cluster.get("external_count") or 0)
                    ref["retained_comparable_count"] = int(
                        cluster.get("external_count") or 0
                    )
                    ref["external_comparable_count"] = int(
                        cluster.get("external_count") or 0
                    )
                    ref["external_project_count"] = int(
                        cluster.get("external_projects") or 0
                    )
                    ref["comp_unit_ids"] = sorted(pool_ids)
                    ref["comp_listing_ids"] = sorted(pool_listing_ids)
                    ref["comparable_psf"] = round(expected_psf, 4)
                    if area:
                        ref["comparable_price"] = round(expected_psf * float(area), 2)
                    if subject_psf:
                        anomaly = (expected_psf - subject_psf) / expected_psf * 100
                        ref["price_anomaly_pct"] = round(anomaly, 2)
                        ref["price_band_penalty"] = _band_penalty(
                            round(anomaly, 2),
                            config.get("credibility", {}).get("price_anomaly_bands", []),
                        )
                        ref["reference_insufficient"] = False
        if str(subject.get("canonical_unit_id") or "") in conflict_units:
            reasons = list(ref.get("material_review_reasons") or [])
            reasons.append("unit_price_conflict")
            ref["material_review_reasons"] = list(dict.fromkeys(reasons))
            ref["reference_insufficient"] = True
        ref.update(_reference_source_metadata(
            [str(item) for item in (ref.get("comp_listing_ids") or [])],
            pool_by_id, config, now,
        ))
        reference_by_unit[unit_id] = ref

    # Attach evidence to every row (duplicates share unit evidence).
    for row in all_rows:
        unit_id = str(row.get("canonical_unit_id") or row.get("listing_id") or "")
        ref = reference_by_unit.get(unit_id, {})
        row["reference_evidence"] = ref
        row["reference_basis"] = ref.get("reference_basis", "REFERENCE_INSUFFICIENT")
        row["reference_confidence"] = ref.get("reference_confidence", "INSUFFICIENT")
        row["comparable_count"] = ref.get("comparable_count", 0)
        row["raw_comparable_count"] = ref.get("raw_comparable_count", 0)
        row["retained_comparable_count"] = ref.get("retained_comparable_count", 0)
        row["same_project_comparable_count"] = ref.get("same_project_comparable_count", 0)
        row["external_comparable_count"] = ref.get("external_comparable_count", 0)
        row["external_project_count"] = ref.get("external_project_count", 0)
        row["supporting_external_count"] = ref.get("supporting_external_count", 0)
        row["supporting_external_project_count"] = ref.get(
            "supporting_external_project_count", 0
        )
        row["reference_conflict"] = bool(ref.get("reference_conflict"))
        row["reference_conflict_reason"] = ref.get("reference_conflict_reason")
        row["asking_reference_basis"] = ref.get("asking_reference_basis")
        row["asking_comparable_psf"] = ref.get("asking_comparable_psf")
        row["transaction_comparable_psf"] = ref.get("transaction_comparable_psf")
        row["comparable_psf"] = ref.get("comparable_psf")
        row["comparable_price"] = ref.get("comparable_price")
        row["price_anomaly_pct"] = ref.get("price_anomaly_pct")
        row["price_band_penalty"] = ref.get("price_band_penalty", 0)
        row["indicative_anomaly_pct"] = ref.get("indicative_anomaly_pct")
        row["small_sample_review_triggered"] = bool(
            ref.get("small_sample_review_triggered")
        )
        row["cluster_review"] = bool(ref.get("cluster_review"))
        row["cluster_ratio"] = ref.get("cluster_ratio")
        row["cluster_independent_expected_psf"] = ref.get(
            "cluster_independent_expected_psf"
        )
        row["cluster_segment_median_psf"] = ref.get("cluster_segment_median_psf")
        row["cross_bedroom_ratio"] = ref.get("cross_bedroom_ratio")
        row["cross_bedroom_diagnostic"] = bool(ref.get("cross_bedroom_diagnostic"))
        row["reference_insufficient"] = bool(ref.get("reference_insufficient"))
        row["unit_price_conflict"] = bool(
            row.get("unit_price_conflict") or row.get("_unit_price_conflict")
        )
        row["reference_status"] = ref.get("reference_status")
        row["reference_excluded_ids"] = "; ".join(
            str(x) for x in ref.get("reference_excluded_ids") or []
        )
        row["reference_exclusion_reasons"] = "; ".join(
            f"{key}:{value}" for key, value in sorted(
                (ref.get("reference_exclusion_reasons") or {}).items()
            )
        )
        row["comp_unit_ids"] = "; ".join(ref.get("comp_unit_ids") or [])
        row["comp_listing_ids"] = "; ".join(ref.get("comp_listing_ids") or [])
        row["transaction_comparable_count"] = ref.get("transaction_comparable_count", 0)
        row["reference_evidence_kind"] = ref.get("reference_evidence_kind", "asking_price")
        for key in (
            "reference_source_population", "reference_source_counts",
            "reference_source_search_purposes",
            "reference_source_acquisition_count",
            "reference_source_dedicated_count",
            "reference_source_transaction_count",
            "reference_source_historical_count",
            "reference_source_outside_acquisition_budget_count",
            "reference_source_unrestricted_coverage",
            "reference_source_observation_age_min_days",
            "reference_source_observation_age_max_days",
            "reference_source_observation_oldest_at",
            "reference_source_observation_newest_at",
            "reference_source_budget_filter_status",
            "reference_source_note",
        ):
            row[key] = ref.get(key)
        if ref.get("material_review_reasons"):
            row["_reference_material_review_reasons"] = list(
                ref["material_review_reasons"]
            )
    return reference_by_unit


__all__ = [
    "build_reference_evidence",
    "build_unit_representatives",
    "reference_for_subject",
    "build_reference_evidence",
]
