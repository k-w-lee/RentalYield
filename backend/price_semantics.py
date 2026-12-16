#!/usr/bin/env python3
"""Provenance-aware price parsing and semantic classification (v3.1).

The old parser accepted the first numeric substring it could find and then
treated it as a whole-unit asking price.  This module deliberately separates
three questions:

1. What raw values did the source payload contain (primary structured value,
   displayed value, fallback value, field paths)?  These are retained forever.
2. What kind of payment does the text describe (whole-unit asking price,
   starting-from price, auction reserve, deposit, booking fee, monthly
   instalment, monthly rent, room/partial share)?
3. Is the evidence strong enough to use the value as a whole-unit price?

Only explicitly supported semantics produce ``WHOLE_UNIT_ASK`` (or
``MONTHLY_RENT`` for rent searches).  A numeric value is never extracted from
an arbitrary marketing sentence: display strings are parsed only when they
carry an explicit currency marker or an explicit k/m suffix (RM350k, RM1.2m).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Mapping

PARSER_VERSION = "3.1.1"

WHOLE_UNIT_ASK = "WHOLE_UNIT_ASK"
STARTING_FROM = "STARTING_FROM"
AUCTION_RESERVE = "AUCTION_RESERVE"
DEPOSIT = "DEPOSIT"
BOOKING_FEE = "BOOKING_FEE"
MONTHLY_INSTALMENT = "MONTHLY_INSTALMENT"
MONTHLY_RENT = "MONTHLY_RENT"
ROOM_OR_PARTIAL_SHARE = "ROOM_OR_PARTIAL_SHARE"
UNKNOWN = "UNKNOWN"

SEMANTIC_TYPES = (
    WHOLE_UNIT_ASK, STARTING_FROM, AUCTION_RESERVE, DEPOSIT, BOOKING_FEE,
    MONTHLY_INSTALMENT, MONTHLY_RENT, ROOM_OR_PARTIAL_SHARE, UNKNOWN,
)

# Semantic types that can be a whole-unit acquisition price.
ACQUISITION_PRICE_TYPES = {WHOLE_UNIT_ASK}
# Types that describe a genuine but unresolved acquisition price.
UNRESOLVED_ACQUISITION_TYPES = {STARTING_FROM, AUCTION_RESERVE, UNKNOWN}
# Types that are never a whole-unit purchase price.
INVALID_ACQUISITION_TYPES = {
    DEPOSIT, BOOKING_FEE, MONTHLY_INSTALMENT, MONTHLY_RENT,
    ROOM_OR_PARTIAL_SHARE,
}

SUPPORTED = "SUPPORTED"
UNRESOLVED = "UNRESOLVED"
INVALID = "INVALID"

DEFAULT_CURRENCY = "MYR"
DEFAULT_DISAGREEMENT_PCT = 1.0
DEFAULT_DISAGREEMENT_MIN_RM = 1000.0

# A suffix is a unit only when it is not the start of an ordinary word
# ("/month" must never be read as "m").  A prefix must not be embedded in a
# word either.
_NUMBER = re.compile(
    r"(?i)(?<![A-Za-z])(?:(?P<prefix>us\$|s\$|\$|rm|myr|usd|sgd|aud|gbp)\s*)?"
    r"(?P<number>-?\d[\d,]*(?:\.\d+)?)\s*"
    r"(?P<suffix>k|m|thousand|million|juta)?(?![A-Za-z])"
)
_HAS_CURRENCY = re.compile(
    r"(?i)(?:^|[^a-z])(?:rm|myr|usd|sgd|aud|gbp|us\$|s\$|\$)"
)
_HAS_SUFFIX = re.compile(
    r"(?i)\d\s*(?:k|m|thousand|million|juta)(?![A-Za-z])"
)
_CURRENCY_TOKENS = re.compile(
    r"(?i)(?<![A-Za-z])(us\$|s\$|\$|rm|myr|usd|sgd|aud|gbp)(?![A-Za-z])"
)
_CURRENCY_MAP = {
    "rm": "MYR", "myr": "MYR", "usd": "USD", "us$": "USD",
    "sgd": "SGD", "s$": "SGD", "aud": "AUD", "gbp": "GBP",
    "$": "UNSPECIFIED_DOLLAR",
}

_CLAUSE_SPLIT = re.compile(
    r"[.;!?\n]+|(?<!\d),(?!\d)|\s+-\s+|\b(?:but|however|except|although)\b",
    re.I,
)

_SEMANTIC_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (BOOKING_FEE, re.compile(
        r"(?i)\b(?:booking\s+fee|booking\s+deposit|book\s*now\s*(?:with|for)?|"
        r"reservation\s+fee|reservation\s+deposit)\b|预订费|订金"
    )),
    (DEPOSIT, re.compile(
        r"(?i)\b(?:deposit|down\s*payment|downpayment|d/?p|earnest\s+money)\b|"
        r"首付|定金"
    )),
    (MONTHLY_INSTALMENT, re.compile(
        r"(?i)\b(?:monthly\s+instal(?:l)?ment|instal(?:l)?ment\s+from|"
        r"monthly\s+payment|per\s+month\s+instal(?:l)?ment)\b|月供"
    )),
    (STARTING_FROM, re.compile(
        r"(?i)(?:\b(?:starting\s+from|starting\s+price|price\s+from|"
        r"starts?\s+from|harga\s+dari|mula\s+dari|serendah)\b|"
        r"\bfrom\s+rm(?=\s*\d)|起价)"
    )),
    (AUCTION_RESERVE, re.compile(
        r"(?i)\b(?:auction\s+reserve(?:\s+price)?|reserve\s+price|"
        r"bank\s+auction|lelong\s+price|harga\s+simpanan|harga\s+lelong|"
        r"tender\s+price|bidding\s+price)\b|拍卖|法拍|保留价"
    )),
    (ROOM_OR_PARTIAL_SHARE, re.compile(
        r"(?i)\b(?:room\s+only|room\s+for\s+(?:sale|rent)|master\s+room\s+for\s+rent|"
        r"single\s+room|bilik\s+sewa|sewa\s+bilik|partial\s+ownership|"
        r"part\s+ownership|half\s+share|fractional\s+ownership|timeshare|"
        r"parking\s+only|car\s*park\s+only)\b|房间出租|房间出售|单间出租|分租|合租|部分产权"
    )),
]

_FREQUENCY_MONTHLY = re.compile(
    r"(?i)(?:/\s*mo(?:nth)?\b|per\s+month\b|monthly\b|/month\b|sebulan|每月|月租)"
)
_FREQUENCY_ONETIME = re.compile(r"(?i)(?:asking\s+price|sale\s+price|whole\s+unit|buyout|one[\s-]*off)")
_FREQUENCY_DAILY = re.compile(
    r"(?i)(?:/\s*(?:day|night)\b|per\s+(?:day|night)\b|daily\b|nightly\b|"
    r"per\s+malam|semalam|每天|日租)"
)
_FREQUENCY_WEEKLY = re.compile(
    r"(?i)(?:/\s*week\b|per\s+week\b|weekly\b|seminggu|每周|周租)"
)
_RENTAL_LONG_TERM = re.compile(
    r"(?i)(?:min(?:imum)?\s*(?:lease\s*|tenancy\s*|rental\s*)?(?:term\s*)?(?:of\s*)?"
    r"(?:1|2|3|6|12)\s*(?:year|years|yr|yrs)|\b(?:minimum|min)\s*12\s*months?\b|"
    r"\b(?:12|6|24)\s*months?\s*(?:lease|tenancy|minimum|min)\b|"
    r"\blong[\s-]*term\b|\btenancy\b|\b1\s*year\s*(?:lease|term|contract)\b)"
)
_RENTAL_SHORT_TERM = re.compile(
    r"(?i)(?:\bshort[\s-]*term\b|\bairbnb\b|\bhomestay\b|\btransient\b|"
    r"\bnightly\b|\bper\s+night\b|\bdaily\s+rental\b|\bweekly\s+rental\b|"
    r"短租|日租|周租|民宿)"
)


def _to_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def parse_numeric_amount(value: Any) -> tuple[float | None, str]:
    """Parse a price-like value, supporting RM, k and m suffixes.

    Returns ``(number, reason)``.  A string is accepted only when it is an
    unambiguous monetary expression (currency marker or k/m suffix) or a pure
    number.  Arbitrary sentences return ``(None, "ambiguous_numeric_text")``.
    """
    if value in (None, ""):
        return None, "missing"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if not math.isfinite(number):
            return None, "non_finite"
        if number <= 0:
            return None, "non_positive"
        return number, "structured_numeric"
    text = str(value).strip()
    if not text:
        return None, "missing"
    matches = [m for m in _NUMBER.finditer(text) if m.group("number")]
    if len(matches) != 1:
        # A range or a marketing sentence with several values is ambiguous.
        return None, "ambiguous_numeric_text" if matches else "no_numeric"
    match = matches[0]
    raw = match.group("number")
    if "," in raw and not re.fullmatch(r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?", raw):
        # "35,00" / "1,20,000" are malformed, not silently regrouped.
        return None, "malformed_numeric"
    number_text = raw.replace(",", "")
    try:
        number = float(number_text)
    except ValueError:
        return None, "malformed_numeric"
    if not math.isfinite(number):
        return None, "non_finite"
    suffix = (match.group("suffix") or "").lower()
    if suffix in {"k", "thousand"}:
        number *= 1_000.0
    elif suffix in {"m", "million", "juta"}:
        number *= 1_000_000.0
    has_marker = bool(match.group("prefix")) or bool(suffix) or "rm" in text.lower()
    # A bare string such as "204,000" in a dedicated price field is fine; a
    # sentence is not.  Reject sentences that merely happen to contain a
    # number.
    letters = re.sub(r"[^A-Za-z]", "", text)
    if not has_marker and len(text) > 20 and len(letters) > 8:
        return None, "ambiguous_numeric_text"
    if not has_marker and not re.fullmatch(r"[\s\d,\.]+", text):
        # e.g. "2 bedrooms, 900 sqft" in the wrong field.
        return None, "ambiguous_numeric_text"
    if number <= 0 or not math.isfinite(number):
        return None, "non_positive" if number <= 0 else "non_finite"
    return number, "parsed"


def currency_tokens(text: str) -> list[str]:
    found: list[str] = []
    for match in _CURRENCY_TOKENS.finditer(str(text or "")):
        value = _CURRENCY_MAP.get(match.group(1).lower(), "")
        if value and value not in found:
            found.append(value)
    return found


def _currency_from_texts(texts: list[str]) -> tuple[str, str]:
    """Return (currency, basis) from explicit currency markers only."""
    found: list[str] = []
    for text in texts:
        for token in currency_tokens(text):
            if token not in found:
                found.append(token)
    if not found:
        # PropertyGuru Malaysia structured prices are MYR when the source
        # carries no currency marker.  This is a validated portal default, not
        # a foreign-currency conversion.
        return DEFAULT_CURRENCY, "propertyguru_malaysia_default"
    if len(found) == 1:
        value = found[0]
        if value == "UNSPECIFIED_DOLLAR":
            return "OTHER", "ambiguous_dollar_marker"
        return value, "explicit_currency_marker"
    if all(token in {"MYR"} for token in found):
        return "MYR", "explicit_currency_marker"
    return "OTHER", "conflicting_currency_markers:" + ",".join(sorted(found))


def _display_number(value: Any) -> float | None:
    """Extract a displayed numeric price without accepting arbitrary prose."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not text:
        return None
    matches = [m for m in _NUMBER.finditer(text) if m.group("number")]
    if len(matches) != 1:
        return None
    match = matches[0]
    has_marker = bool(match.group("prefix")) or bool(match.group("suffix"))
    if not has_marker and not re.fullmatch(r"[\s\d,\.]+", text):
        return None
    number, _ = parse_numeric_amount(text)
    return number


def _clauses(text: str) -> list[str]:
    return [part.strip() for part in _CLAUSE_SPLIT.split(text or "") if part and part.strip()]


def _clause_with_amount(text: str, amount: float | None) -> str:
    """Return the clause that contains the advertised amount, if any."""
    clauses = _clauses(text)
    if amount is None:
        return " ".join(clauses)
    for clause in clauses:
        for match in _NUMBER.finditer(clause):
            number, _ = parse_numeric_amount(match.group(0))
            if number is not None and amount > 0 and abs(number - amount) <= max(
                1_000.0, amount * 0.02,
            ):
                return clause
    # The text may use "350k" while the structured value is 350000; the
    # numeric parser above handles that comparison.  If no clause matches,
    # return the first clause containing a price-like token.
    for clause in clauses:
        if _HAS_CURRENCY.search(clause) or _HAS_SUFFIX.search(clause):
            return clause
    return " ".join(clauses)


def _frequency_from_text(text: str) -> str | None:
    if not text:
        return None
    if _FREQUENCY_DAILY.search(text):
        return "daily"
    if _FREQUENCY_WEEKLY.search(text):
        return "weekly"
    if _FREQUENCY_MONTHLY.search(text):
        return "monthly"
    if _FREQUENCY_ONETIME.search(text):
        return "one_time"
    return None


def _rental_term_from_text(text: str) -> str:
    if not text:
        return ""
    if _RENTAL_SHORT_TERM.search(text):
        return "short_term"
    if _RENTAL_LONG_TERM.search(text):
        return "long_term"
    return ""


def _semantic_from_text(clause: str, amount: float | None) -> str | None:
    if not clause:
        return None
    for semantic, pattern in _SEMANTIC_PATTERNS:
        if pattern.search(clause):
            # A bare "deposit" mention beside an explicit whole-unit price is
            # handled by clause separation.  Inside this clause the price is
            # described as that payment, so the semantic applies.
            return semantic
    return None


def _entry_texts(entry: Mapping[str, Any]) -> dict[str, str]:
    listing_data = entry.get("listingData", {}) or {}
    price = listing_data.get("price")
    price_dict = price if isinstance(price, Mapping) else {}
    standard = listing_data.get("additionalData", {}) or {}
    ga = entry.get("gaProduct") or {}
    return {
        "title": " ".join(str(value or "") for value in (
            listing_data.get("localizedTitle"), listing_data.get("propertyName"),
            listing_data.get("title"),
        )),
        "price_pretty": str(
            price_dict.get("pretty") or price_dict.get("display")
            or listing_data.get("pricePretty") or ""
        ),
        "price_type": str(
            price_dict.get("priceType") or price_dict.get("type")
            or standard.get("priceType") or ""
        ),
        "ga_price": str(ga.get("price") or ""),
        "address": str(listing_data.get("fullAddress") or ""),
    }


def _hash_payload(entry: Mapping[str, Any]) -> str:
    try:
        encoded = json.dumps(entry, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        encoded = repr(entry)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def parse_price_details(
    entry: Mapping[str, Any],
    *,
    listing_purpose: str = "sale",
    observed_at: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse a PropertyGuru price with provenance and semantics.

    ``listing_purpose`` is ``"sale"`` or ``"rent"``.  The returned dict keeps
    both the raw values and the decision so the audit trail can explain why a
    value was or was not used.
    """
    listing_data = entry.get("listingData", {}) or {}
    price = listing_data.get("price")
    price_dict = price if isinstance(price, Mapping) else {}
    source_type_code = str(
        listing_data.get("typeCode")
        or (listing_data.get("property", {}) or {}).get("typeCode")
        or listing_data.get("listingType")
        or ""
    ).upper()
    verified_rent_schema = bool(
        listing_purpose == "rent" and source_type_code in {"RENT", "RENTAL"}
    )
    texts = _entry_texts(entry)
    dq = (config or {}).get("data_quality", {})
    if listing_purpose == "rent":
        disagreement_pct = float(
            dq.get("rent_price_disagreement_pct", dq.get("price_disagreement_pct", 5.0))
        )
        disagreement_min = float(
            dq.get(
                "rent_price_disagreement_min_rm",
                dq.get("price_disagreement_min_rm", 200.0),
            )
        )
    else:
        disagreement_pct = float(dq.get("price_disagreement_pct", DEFAULT_DISAGREEMENT_PCT))
        disagreement_min = float(dq.get("price_disagreement_min_rm", DEFAULT_DISAGREEMENT_MIN_RM))

    primary_raw = price_dict.get("value", price if not isinstance(price, Mapping) else None)
    display_raw = (
        price_dict.get("pretty") or price_dict.get("display")
        or listing_data.get("pricePretty")
    )
    fallback_raw = (entry.get("gaProduct") or {}).get("price")
    field_path = "listingData.price.value" if primary_raw not in (None, "") else ""

    primary_number, primary_reason = parse_numeric_amount(primary_raw)
    fallback_number, fallback_reason = parse_numeric_amount(fallback_raw)
    display_number = _display_number(display_raw)

    raw_primary = "" if primary_raw in (None, "") else str(primary_raw)
    raw_fallback = "" if fallback_raw in (None, "") else str(fallback_raw)
    raw_display = "" if display_raw in (None, "") else str(display_raw)

    works = list(texts.values())
    combined = " ".join(works)
    currency, currency_basis = _currency_from_texts([
        raw_primary, raw_display, raw_fallback,
        texts["title"], texts["price_pretty"], texts["price_type"],
        texts["ga_price"], texts["address"],
    ])
    expected_frequency = "monthly" if listing_purpose == "rent" else "one_time"
    explicit_frequency = _frequency_from_text(
        " ".join((
            texts["price_pretty"], texts["price_type"], texts["ga_price"],
            texts["title"], raw_display,
        ))
    )
    frequency_explicit = explicit_frequency is not None
    payment_frequency = explicit_frequency or expected_frequency
    rental_term_text = " ".join((
        texts["title"], texts["price_pretty"], texts["price_type"],
        raw_display, texts["ga_price"],
    ))
    rental_term = _rental_term_from_text(rental_term_text) if listing_purpose == "rent" else ""
    if listing_purpose == "rent" and not rental_term:
        rental_term_status = "standard_monthly_unconfirmed"
    else:
        rental_term_status = rental_term or "not_applicable"

    selected_amount = primary_number if primary_number is not None else (
        display_number if display_number is not None else fallback_number
    )
    if selected_amount is None:
        selected_amount = fallback_number
    # Determine the clause around the advertised amount.  Prefer the display
    # text, then the title, so "Selling RM350k, booking fee RM5k" does not
    # classify RM350k as a booking fee.
    title_clause = _clause_with_amount(texts["title"], selected_amount)
    display_clause = _clause_with_amount(texts["price_pretty"], selected_amount)
    type_clause = _clause_with_amount(texts["price_type"], selected_amount)
    semantic_clause = " ".join(
        clause for clause in (display_clause, title_clause, type_clause) if clause
    )
    semantic = _semantic_from_text(semantic_clause, selected_amount)

    # Frequency-specific monthly prices.
    if semantic is None and payment_frequency == "monthly":
        if listing_purpose == "rent":
            semantic = MONTHLY_RENT
        else:
            semantic = MONTHLY_INSTALMENT
    if semantic is None:
        if listing_purpose == "rent":
            semantic = MONTHLY_RENT
        elif primary_number is not None or display_number is not None or fallback_number is not None:
            semantic = WHOLE_UNIT_ASK
        else:
            semantic = UNKNOWN

    # A rent search must not turn a sale price or deposit into monthly rent.
    if listing_purpose == "rent":
        if semantic in {WHOLE_UNIT_ASK, AUCTION_RESERVE, ROOM_OR_PARTIAL_SHARE}:
            semantic = UNKNOWN
        elif semantic in {DEPOSIT, BOOKING_FEE, STARTING_FROM}:
            pass  # remains non-rent semantic
        elif semantic == MONTHLY_INSTALMENT:
            semantic = UNKNOWN

    reasons: list[str] = []
    price_value = primary_number
    if price_value is None:
        price_value = display_number if display_number is not None else fallback_number
        if price_value is not None:
            if display_number is not None:
                field_path = "listingData.price.pretty"
            elif fallback_number is not None:
                field_path = "gaProduct.price"
    if primary_raw not in (None, "") and primary_number is None:
        reasons.append(f"primary_price_unparseable:{primary_reason}")
    if fallback_raw not in (None, "") and fallback_number is None:
        reasons.append(f"fallback_price_unparseable:{fallback_reason}")

    # Conflict checks use the configured material disagreement threshold.
    def _disagree(a: float | None, b: float | None) -> bool:
        if a is None or b is None:
            return False
        return abs(a - b) > max(disagreement_min, disagreement_pct / 100.0 * max(abs(a), 1.0))

    conflicts: list[str] = []
    if _disagree(primary_number, display_number):
        conflicts.append(
            f"primary_vs_display:{primary_number:g}!={display_number:g}"
        )
    if _disagree(primary_number, fallback_number):
        conflicts.append(
            f"primary_vs_fallback:{primary_number:g}!={fallback_number:g}"
        )
    if display_number is not None and fallback_number is not None and primary_number is None:
        if _disagree(display_number, fallback_number):
            conflicts.append(
                f"display_vs_fallback:{display_number:g}!={fallback_number:g}"
            )

    status = SUPPORTED
    if price_value is None or price_value <= 0 or not math.isfinite(price_value):
        status = INVALID
        reasons.append("price_missing_or_non_positive")
    elif currency != DEFAULT_CURRENCY:
        status = UNRESOLVED
        reasons.append("currency_not_validated")
    elif conflicts:
        status = UNRESOLVED
        reasons.extend(conflicts)
    elif semantic in ACQUISITION_PRICE_TYPES:
        status = SUPPORTED
    elif semantic == MONTHLY_RENT and listing_purpose == "rent":
        status = SUPPORTED
    elif semantic in UNRESOLVED_ACQUISITION_TYPES:
        status = UNRESOLVED
        reasons.append(f"price_semantics_{semantic.lower()}")
    elif semantic in INVALID_ACQUISITION_TYPES:
        status = INVALID
        reasons.append(f"price_semantics_{semantic.lower()}")
    elif semantic == MONTHLY_RENT and listing_purpose == "sale":
        status = INVALID
        reasons.append("monthly_rent_in_sale_listing")
    else:
        status = UNRESOLVED
        reasons.append("price_semantics_unknown")

    # Payment frequency validation.
    if (
        listing_purpose == "sale"
        and payment_frequency in {"monthly", "daily", "weekly"}
        and status != INVALID
    ):
        status = UNRESOLVED
        reasons.append("sale_price_marked_recurring")
    if listing_purpose == "rent":
        if payment_frequency != "monthly":
            status = UNRESOLVED
            reasons.append("rent_price_not_monthly")
        elif not frequency_explicit:
            if verified_rent_schema:
                # PropertyGuru's RENT result schema with a structured monthly
                # price is the verified source-schema basis for monthly rent.
                # The tenancy duration is still not established by this field.
                reasons.append("rent_frequency_from_verified_rent_schema")
            else:
                status = UNRESOLVED
                reasons.append("rent_price_frequency_not_explicit")
        if rental_term == "short_term":
            status = UNRESOLVED
            reasons.append("rent_short_term_semantics")
        if semantic in {DEPOSIT, BOOKING_FEE, STARTING_FROM, MONTHLY_INSTALMENT}:
            status = UNRESOLVED
            reasons.append("rent_price_not_monthly_rent")
        if currency != DEFAULT_CURRENCY:
            status = UNRESOLVED
            reasons.append("currency_not_validated")
    if listing_purpose == "sale" and currency != DEFAULT_CURRENCY:
        status = UNRESOLVED
        reasons.append("currency_not_validated")

    qualifier = {
        WHOLE_UNIT_ASK: "asking",
        STARTING_FROM: "starting_from",
        AUCTION_RESERVE: "auction_reserve",
        DEPOSIT: "deposit",
        BOOKING_FEE: "booking_fee",
        MONTHLY_INSTALMENT: "monthly_instalment",
        MONTHLY_RENT: "monthly_rent",
        ROOM_OR_PARTIAL_SHARE: "room_or_partial",
        UNKNOWN: "unknown",
    }.get(semantic, "unknown")

    return {
        "price": price_value,
        "raw_price_primary": raw_primary,
        "raw_price_fallback": raw_fallback,
        "raw_price_display": raw_display,
        "price_field_path": field_path,
        "currency": currency,
        "currency_basis": currency_basis,
        "payment_frequency": payment_frequency,
        "payment_frequency_explicit": frequency_explicit,
        "rental_term_status": rental_term_status,
        "rental_term": rental_term,
        "price_qualifier": qualifier,
        "price_semantic_type": semantic,
        "price_semantic_status": status,
        "parser_version": PARSER_VERSION,
        "source_payload_hash": _hash_payload(entry),
        "source_observed_at": observed_at or "",
        "price_parser_reasons": "; ".join(dict.fromkeys(reasons)),
        "price_conflicts": conflicts,
        "primary_price_value": primary_number,
        "display_price_value": display_number,
        "fallback_price_value": fallback_number,
        "listing_purpose": listing_purpose,
        "price_parser_inputs": {
            "primary": primary_raw,
            "display": display_raw,
            "fallback": fallback_raw,
            "title": texts["title"][:500],
            "price_type": texts["price_type"][:200],
        },
    }


def semantic_status_for_row(row: Mapping[str, Any]) -> str:
    """Return the semantic status stored on a row, with legacy fallback.

    Legacy rows have no semantic fields; a positive structured price is
    retained for audit but marked UNRESOLVED because its semantics were never
    validated.  The pipeline can recompute from retained metadata when
    available.
    """
    status = str(row.get("price_semantic_status") or "").upper()
    if status in {SUPPORTED, UNRESOLVED, INVALID}:
        return status
    price = row.get("price")
    try:
        value = float(price)
    except (TypeError, ValueError):
        return INVALID
    if not math.isfinite(value) or value <= 0:
        return INVALID
    return UNRESOLVED


__all__ = [
    "PARSER_VERSION",
    "SEMANTIC_TYPES",
    "WHOLE_UNIT_ASK", "STARTING_FROM", "AUCTION_RESERVE", "DEPOSIT",
    "BOOKING_FEE", "MONTHLY_INSTALMENT", "MONTHLY_RENT",
    "ROOM_OR_PARTIAL_SHARE", "UNKNOWN",
    "ACQUISITION_PRICE_TYPES", "UNRESOLVED_ACQUISITION_TYPES",
    "INVALID_ACQUISITION_TYPES",
    "SUPPORTED", "UNRESOLVED", "INVALID",
    "parse_numeric_amount",
    "parse_price_details",
    "semantic_status_for_row",
]
