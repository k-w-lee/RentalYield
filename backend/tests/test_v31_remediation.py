#!/usr/bin/env python3
"""v3.1 regression and acceptance tests (deterministic, offline fixtures).

All external HTTP and AI calls are mocked or avoided.  Fixtures are synthetic
and are never inserted into production databases or outputs.
"""

from __future__ import annotations

import copy
import csv
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import analysis_columns as ac  # noqa: E402
import credibility  # noqa: E402
import evidence  # noqa: E402
import excel_export  # noqa: E402
import history  # noqa: E402
import identity  # noqa: E402
import net_worth as nw  # noqa: E402
import pg_common as pgb  # noqa: E402
import price_semantics as ps  # noqa: E402
import project_ranking  # noqa: E402
import ranking_v3  # noqa: E402
import reference_engine  # noqa: E402
import rent_proxy as rp  # noqa: E402
import scraper  # noqa: E402
import v3_pipeline  # noqa: E402
import verification  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
with open(ROOT / "backend" / "config.yaml", encoding="utf-8") as handle:
    CONFIG = yaml.safe_load(handle)

NOW_ISO = "2026-12-16T00:00:00Z"


def iso(days_ago: int = 0) -> str:
    return (
        datetime(2026, 12, 16, tzinfo=timezone.utc) - timedelta(days=days_ago)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")


def sale_card(
    listing_id=1, price=350000, title="Test Project", floor_area=1000,
    area_text="1,000 sqft", type_code="SALE", price_pretty=None,
    ga_price=None, property_name=None, region="Selangor",
):
    listing = {
        "id": listing_id,
        "localizedTitle": title,
        "typeCode": type_code,
        "price": {"value": price},
        "bedrooms": 3,
        "bathrooms": 2,
        "floorArea": floor_area,
        "listingFeatures": [
            {"text": area_text, "dataAutomationId": "listing-card-v2-area"},
            {"text": "3", "dataAutomationId": "listing-card-v2-bedrooms"},
            {"text": "Condominium", "dataAutomationId": "listing-card-v2-unit-type"},
            {"text": "Freehold", "dataAutomationId": "listing-card-v2-tenure"},
            {"text": "Built: 2019", "dataAutomationId": "listing-card-v2-build-year"},
        ],
        "additionalData": {"districtText": "Test", "regionText": region},
        "fullAddress": "Test address",
        "url": f"https://www.propertyguru.com.my/property-listing/test-{listing_id}",
        "agent": {"name": "Agent One", "license": "REN1"},
    }
    if price_pretty is not None:
        listing["price"]["pretty"] = price_pretty
    if property_name is not None:
        listing["propertyName"] = property_name
    entry = {"listingData": listing}
    if ga_price is not None:
        entry["gaProduct"] = {"price": str(ga_price)}
    return entry


def sale_row(idx=1, **overrides):
    """A fully evidence-qualified synthetic sale row for unit tests."""
    price = overrides.pop("price", 600000)
    area = overrides.pop("area_sqft", 900)
    bedrooms = overrides.pop("bedrooms", 3)
    project = overrides.pop("project_name", "Test Project")
    state = overrides.pop("state", "Selangor")
    project_id = overrides.pop(
        "canonical_project_id", identity.canonical_project_id(project, state)
    )
    agent = overrides.pop("agent", f"Agent {idx % 3}")
    row = {
        "listing_id": idx,
        "project_name": project,
        "listing_title": project,
        "state": state,
        "area_name": "Test",
        "canonical_project_id": project_id,
        "canonical_unit_id": f"unit-{idx}",
        "price": price,
        "area_sqft": area,
        "bedrooms": bedrooms,
        "bedrooms_raw": str(bedrooms),
        "bedrooms_status": "known",
        "bathrooms": 2,
        "psf": price / area,
        "property_type": "Condominium",
        "layout_type": "standard",
        "tenure": "Freehold",
        "build_year": 2019,
        "listing_status": "active",
        "sale_scraped_at": NOW_ISO,
        "url": f"https://example.test/{idx}",
        "listing_agent": agent,
        "agent_identifier": agent,
        "price_semantic_type": "WHOLE_UNIT_ASK",
        "price_semantic_status": "SUPPORTED",
        "price_qualifier": "asking",
        "price_field_path": "listingData.price.value",
        "currency": "MYR",
        "payment_frequency": "one_time",
        "parser_version": "3.1.0",
        "source_payload_hash": f"hash-{idx}",
        "source_observed_at": NOW_ISO,
        "area_unit_status": "sqft",
        "area_source_unit": "sqft",
        "area_source_value": area,
        "transaction_type": "SUBSALE",
        "transaction_type_status": "CONFIRMED",
        "project_identity_status": "SUPPORTED",
        "creditibility_placeholder": None,
        "rent_confidence": "high",
        "compatible_rent_count": 5,
        "independent_rent_count": 5,
        "rent_sample_count": 5,
        "rent_estimate_eligible": True,
        "matched_rent_unit_ids": [f"rent-{i}" for i in range(5)],
        "rent_observed_at": NOW_ISO,
        "monthly_rent": 2850,
        "monthly_maintenance": 0.35 * area,
        "monthly_repairs": 142.5,
        "monthly_vacancy": 237.4,
        "monthly_tax_insurance": 100,
        "monthly_agent_fee": 0,
        "monthly_tenant_placement": 0,
        "monthly_operating_costs": 794.9,
        "interest_rate_pct": 4.1,
        "stress_interest_rate_pct": 5.1,
        "annual_rent": 34200,
        "annual_noi": 24000,
        "monthly_noi": 2000,
        "monthly_loan": 2000,
        "cash_invested": 120000,
        "net_worth_monthly": 200,
        "net_monthly_cash_flow": 100,
        "stress_net_monthly_cash_flow": 50,
        "stress_dscr": 1.1,
        "gross_yield_pct": 5.7,
        "net_yield_pct": 3.0,
        "cash_on_cash_return_pct": 4.0,
        "total_acquisition_costs": 25000,
        "loan_amount": price * 0.9,
        "recurring_after_tax_cash_flow": 80,
        "total_initial_cash_invested_including_renovation": 120000,
        "cash_invested": 120000,
        "cumulative_wealth_creation_5y": 12000,
        "capital_efficiency_5y": 0.1,
        "detail_fetched_at": NOW_ISO,
        "detail_status": "active",
        "detail_fields_matched": True,
        "evidence_level": "DETAIL_FIELDS_MATCHED",
        "verification_freshness_status": "ACTIVE",
        "credibility_score": 90,
        "credibility_eligible": "yes",
        "risk_level": "LOW",
        "material_review_required": False,
        "requires_manual_verification": "no",
        # An ordinary independently corroborated reference for this synthetic
        # fully-qualified unit fixture.  Tests that run the real reference
        # engine overwrite these fields.
        "reference_basis": "NEARBY_PROJECT_ASKING",
        "reference_confidence": "NEARBY_PROJECT_ASKING",
        "reference_evidence_kind": "asking_price",
        "reference_insufficient": False,
        "comparable_count": 10,
        "raw_comparable_count": 10,
        "retained_comparable_count": 10,
        "external_comparable_count": 10,
        "external_project_count": 3,
        "price_anomaly_pct": None,
        "cluster_review": False,
        "small_sample_review_triggered": False,
    }
    row.pop("creditibility_placeholder", None)
    row.update(overrides)
    if "gross_yield_pct" not in overrides and row.get("monthly_rent") and row.get("price"):
        row["gross_yield_pct"] = round(
            float(row["monthly_rent"]) * 12.0 / float(row["price"]) * 100.0, 2
        )
    if "annual_rent" not in overrides and "monthly_rent" in overrides and row.get("monthly_rent"):
        row["annual_rent"] = round(float(row["monthly_rent"]) * 12.0, 2)
    if (
        "annual_rent" not in overrides
        and "gross_yield_pct" in overrides
        and row.get("price")
    ):
        row["annual_rent"] = round(
            float(row["gross_yield_pct"]) / 100.0 * float(row["price"]), 2
        )
    if "monthly_vacancy" not in overrides and "monthly_rent" in overrides and row.get("monthly_rent"):
        row["monthly_vacancy"] = round(float(row["monthly_rent"]) * 0.0833, 2)
    return row


def evaluate(rows, reference_rows=None):
    credibility.evaluate_listings(
        rows, CONFIG, checked_at=NOW_ISO, reference_rows=reference_rows,
    )
    return rows


def project_rows(count=5, start=1, **overrides):
    return [sale_row(i, **overrides) for i in range(start, start + count)]


def rent_item(
    idx=1, project="Test Project", rent=3000, bedrooms=3, area=900,
    region="Kuala Lumpur", **overrides,
):
    row = {
        "id": idx,
        "rent": rent,
        "bedrooms": bedrooms,
        "bedrooms_raw": str(bedrooms),
        "bathrooms": 2,
        "area_sqft": area,
        "area_source_value": area,
        "area_source_unit": "sqft",
        "area_unit_status": "sqft",
        "project_title": project,
        "property_type": "Condominium",
        "layout_type": "standard",
        "whole_unit_status": "whole",
        "rental_frequency": "monthly",
        "furnishing_status": "unknown",
        "agent_identifier": f"agent-{idx}",
        "district": "Test",
        "region": region,
        "url": f"https://example.test/rent-{idx}",
        "source_query": project,
        "observed_at": NOW_ISO,
        "canonical_rent_unit_id": f"rent-unit-{idx}",
    }
    row.update(overrides)
    return row


class PriceParserV31Tests(unittest.TestCase):
    def test_t01_include_price_false_omits_both_parameters(self):
        url = pgb.build_search_url("sale", 1, freetext="Cheras", include_price=False)
        self.assertNotIn("minPrice", url)
        self.assertNotIn("maxPrice", url)
        reference = pgb.build_search_url(
            "sale", 1, freetext="Cheras", purpose="market_reference",
        )
        self.assertNotIn("minPrice", reference)
        self.assertNotIn("maxPrice", reference)

    def test_t02_reference_parser_accepts_2m_without_acquisition_shortlist(self):
        entry = sale_card(listing_id=10, price=2_000_000, area_text="1,200 sqft",
                          floor_area=1200)
        self.assertIsNone(
            scraper.parse_sale_listing(entry, "Test", "Selangor", None, CONFIG)
        )
        row = scraper.parse_sale_listing(
            entry, "Test", "Selangor", None, CONFIG, mode="market_reference",
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["price"], 2_000_000.0)
        self.assertEqual(row["search_purpose"], "market_reference")

    def test_t03_structured_full_unit_price(self):
        details = pgb.parse_price_details(sale_card(price=350000), config=CONFIG)
        self.assertEqual(details["price"], 350000.0)
        self.assertEqual(details["price_semantic_type"], "WHOLE_UNIT_ASK")
        self.assertEqual(details["price_semantic_status"], "SUPPORTED")

    def test_t04_rm_k_and_m_units_parse_when_explicit(self):
        self.assertEqual(ps.parse_numeric_amount("RM350k")[0], 350000.0)
        self.assertEqual(ps.parse_numeric_amount("RM 1.2m")[0], 1_200_000.0)
        details = pgb.parse_price_details(
            sale_card(price=1_200_000, price_pretty="RM 1.2m"), config=CONFIG,
        )
        self.assertEqual(details["price"], 1_200_000.0)
        self.assertEqual(details["price_semantic_status"], "SUPPORTED")

    def test_t05_deposit_instalment_and_rent_do_not_become_sale_prices(self):
        cases = [
            ("RM 300K is only the deposit", 300000),
            ("RM 1,500 monthly instalment", 1500),
            ("RM 2,500 monthly rent", 2500),
        ]
        for title, price in cases:
            details = pgb.parse_price_details(
                sale_card(price=price, title=title), config=CONFIG,
            )
            self.assertEqual(details["price_semantic_status"], "INVALID", title)
            self.assertIsNone(
                scraper.parse_sale_listing(
                    sale_card(price=price, title=title),
                    "Test", "Selangor", None, CONFIG,
                ),
                title,
            )

    def test_t06_conflicting_prices_are_unresolved(self):
        entry = sale_card(
            price=600000, price_pretty="RM 500,000", ga_price=600000,
        )
        details = pgb.parse_price_details(entry, config=CONFIG)
        self.assertEqual(details["price_semantic_status"], "UNRESOLVED")
        self.assertTrue(details["price_conflicts"])
        row = scraper.parse_sale_listing(
            entry, "Test", "Selangor", None, CONFIG,
        )
        self.assertEqual(row["price_semantic_status"], "UNRESOLVED")

    def test_t07_booking_fee_text_with_explicit_whole_unit_price(self):
        entry = sale_card(
            price=350000, title="Selling RM350k, booking fee RM5k",
            price_pretty="RM 350,000",
        )
        details = pgb.parse_price_details(entry, config=CONFIG)
        self.assertEqual(details["price_semantic_type"], "WHOLE_UNIT_ASK")
        self.assertEqual(details["price_semantic_status"], "SUPPORTED")
        row = scraper.parse_sale_listing(
            entry, "Test", "Selangor", None, CONFIG,
        )
        self.assertIsNotNone(row)
        rows = [sale_row(1, listing_title=row["project_name"],
                         price=row["price"],
                         price_semantic_type=row["price_semantic_type"],
                         price_semantic_status=row["price_semantic_status"])]
        rows += project_rows(5, start=2)
        evaluate(rows)
        self.assertNotIn("bait_price", rows[0]["_hard_flags"])

    def test_t08_starting_from_remains_unresolved(self):
        entry = sale_card(price=350000, title="From RM350k")
        details = pgb.parse_price_details(entry, config=CONFIG)
        self.assertEqual(details["price_semantic_type"], "STARTING_FROM")
        self.assertEqual(details["price_semantic_status"], "UNRESOLVED")
        row = scraper.parse_sale_listing(
            entry, "Test", "Selangor", None, CONFIG,
        )
        self.assertIsNotNone(row)
        rows = [sale_row(
            1, price=row["price"],
            price_semantic_type=row["price_semantic_type"],
            price_semantic_status=row["price_semantic_status"],
        )]
        rows += project_rows(5, start=2)
        evaluate(rows)
        self.assertNotIn("bait_price", rows[0]["_hard_flags"])
        self.assertTrue(rows[0]["material_review_required"])

    def test_t09_square_metres_and_unknown_units(self):
        self.assertAlmostEqual(pgb.parse_area_text("100 sqm")["area_sqft"], 1076.391, places=2)
        self.assertEqual(
            pgb.parse_area_text("1,000 sqft")["area_unit_status"], "sqft",
        )
        unknown = pgb.parse_area_text("900")
        self.assertIsNone(unknown["area_sqft"])
        self.assertEqual(unknown["area_unit_status"], "unknown")
        row = scraper.parse_sale_listing(
            sale_card(area_text="900", floor_area=900),
            "Test", "Selangor", None, CONFIG,
        )
        self.assertIsNotNone(row)
        self.assertIsNone(row["area_sqft"])
        self.assertEqual(row["area_unit_status"], "unknown")

    def test_t10_non_finite_negative_and_malformed_prices_fail_safely(self):
        for value in ("-500", float("nan"), float("inf"), "350,,000", "RM abc"):
            number, _reason = ps.parse_numeric_amount(value)
            self.assertIsNone(number, repr(value))
        self.assertIsNone(
            scraper.parse_sale_listing(
                sale_card(price=0, title="Zero price"),
                "Test", "Selangor", None, CONFIG,
            )
        )


class IdentityAndDedupV31Tests(unittest.TestCase):
    def test_t11_same_name_different_locations_do_not_share_populations(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "rent.db")
            rp.create_rent_cache_schema(db)
            kl = "kuala-lumpur::same-project"
            sel = "selangor::same-project"
            rp.replace_project_rents(
                db, "Same Project", [rent_item(i, "Same Project", 3000)
                                     for i in range(1, 6)],
                canonical_project_id=kl, state="Kuala Lumpur", config=CONFIG,
            )
            rp.replace_project_rents(
                db, "Same Project", [rent_item(i, "Same Project", 4000, region="Selangor")
                                     for i in range(11, 16)],
                canonical_project_id=sel, state="Selangor", config=CONFIG,
            )
            lookup = rp.RentLookup(db, config=CONFIG)
            ambiguous = lookup.lookup_compatible(
                "Same Project", 3, 900, config=CONFIG,
            )
            self.assertIsNone(ambiguous["monthly_rent"])
            self.assertIn("ambiguous", ambiguous["rent_exclusion_reason"])
            kl_result = lookup.lookup_compatible(
                "Same Project", 3, 900, canonical_project_id=kl, config=CONFIG,
            )
            sel_result = lookup.lookup_compatible(
                "Same Project", 3, 900, canonical_project_id=sel, config=CONFIG,
            )
            self.assertAlmostEqual(kl_result["raw_median_asking_rent"], 3000.0)
            self.assertAlmostEqual(sel_result["raw_median_asking_rent"], 4000.0)

    def test_t12_phases_and_towers_remain_distinct(self):
        ids = {
            identity.canonical_project_id("Project X Phase 1", "Selangor"),
            identity.canonical_project_id("Project X Phase 2", "Selangor"),
            identity.canonical_project_id("Residence A Tower 1", "Selangor"),
            identity.canonical_project_id("Residence A Tower 2", "Selangor"),
        }
        self.assertEqual(len(ids), 4)

    def test_t13_distinct_units_identical_price_bedrooms_area_retained(self):
        rows = [
            {"listing_id": 1, "listing_url": "u1", "project_name": "A",
             "price": 500, "area_sqft": 800, "bedrooms": 2},
            {"listing_id": 2, "listing_url": "u2", "project_name": "A",
             "price": 500, "area_sqft": 800, "bedrooms": 2},
        ]
        self.assertEqual(
            [r["listing_id"] for r in scraper.deduplicate_listings(rows)],
            [1, 2],
        )

    def test_t14_five_agent_ads_for_one_physical_unit_count_once(self):
        rows = []
        for idx in range(1, 6):
            rows.append(sale_row(
                idx, agent=f"Agent {idx}",
                listing_title="Unit A-12-3 Test Project",
                unit_token="a-12-3", canonical_unit_id="unit-same",
            ))
        rows += [sale_row(i) for i in range(10, 16)]
        evaluate(rows)
        self.assertEqual(rows[0]["_duplicate_group_size"], 5)
        self.assertEqual(rows[0]["canonical_unit_id"], "unit-same")
        self.assertEqual(
            sum(1 for row in rows if row["canonical_unit_id"] == "unit-same"), 5,
        )

    def test_t15_conflicting_ads_flagged_not_resolved_by_score_or_price(self):
        rows = [
            sale_row(20, price=700000, canonical_unit_id="unit-conflict",
                     unit_token="b-1-1", adjusted_score=99),
            sale_row(21, price=500000, canonical_unit_id="unit-conflict",
                     unit_token="b-1-1", adjusted_score=1),
        ]
        rows += [sale_row(i) for i in range(1, 6)]
        evaluate(rows)
        conflict_rows = [row for row in rows if row["canonical_unit_id"] == "unit-conflict"]
        self.assertTrue(all(row["unit_price_conflict"] for row in conflict_rows))
        self.assertTrue(all(row["material_review_required"] for row in conflict_rows))
        self.assertTrue(all(row["project_rank_eligible"] is False for row in conflict_rows))

    def test_t16_rent_listing_cannot_be_reassigned_between_projects(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "rent.db")
            rp.create_rent_cache_schema(db)
            project_a = "kuala-lumpur::project-a"
            project_b = "kuala-lumpur::project-b"
            listing = rent_item(1, "Project A", 3000)
            rp.replace_project_rents(
                db, "Project A", [listing], canonical_project_id=project_a,
                state="Kuala Lumpur", config=CONFIG,
            )
            listing_b = dict(listing, project_title="Project B", source_query="Project B")
            rp.replace_project_rents(
                db, "Project B", [listing_b], canonical_project_id=project_b,
                state="Kuala Lumpur", config=CONFIG,
            )
            conn = sqlite3.connect(db)
            try:
                statuses = {
                    row[0] for row in conn.execute(
                        "SELECT match_status FROM rent_listing_projects WHERE listing_id = 1"
                    )
                }
                observation = conn.execute(
                    "SELECT identity_ambiguous FROM rent_observations WHERE listing_id = 1"
                ).fetchone()
            finally:
                conn.close()
            self.assertEqual(statuses, {"AMBIGUOUS"})
            self.assertEqual(observation[0], 1)
            lookup = rp.RentLookup(db, config=CONFIG)
            for project_id in (project_a, project_b):
                result = lookup.lookup_compatible(
                    "Project A", 3, 900, canonical_project_id=project_id,
                    config=CONFIG,
                )
                self.assertIsNone(result["monthly_rent"])


class CredibilityV31Tests(unittest.TestCase):
    def test_t17_five_unit_project_extreme_anomaly_is_reviewed(self):
        rows = [sale_row(1, price=123000)]
        rows += [sale_row(i, price=404000) for i in range(2, 6)]
        evaluate(rows)
        self.assertEqual(rows[0]["comparable_count"], 4)
        self.assertTrue(rows[0]["material_review_required"])
        self.assertIn("small_sample_price_discrepancy", rows[0]["risk_reasons"])

    def test_t18_two_comparable_discount_is_review_not_fraud(self):
        rows = [sale_row(1, price=123000)]
        rows += [sale_row(i, price=404000) for i in range(2, 4)]
        evaluate(rows)
        self.assertEqual(rows[0]["credibility_eligible"], "yes")
        self.assertEqual(rows[0]["_hard_flags"], [])
        self.assertTrue(rows[0]["material_review_required"])
        self.assertEqual(rows[0]["reference_basis"], "SMALL_SAMPLE_INDICATIVE")

    def test_t19_systematically_cheap_cluster_triggers_review(self):
        cheap = [sale_row(i, price=123000, area_sqft=1200, project_name="Cheap Project")
                 for i in range(1, 6)]
        external = []
        for offset, project in enumerate(("Project B", "Project C", "Project D")):
            for i in range(1, 5):
                external.append(sale_row(
                    100 + offset * 10 + i, price=600000, area_sqft=1000,
                    project_name=project,
                ))
        rows = cheap + external
        evaluate(rows)
        self.assertTrue(rows[0]["cluster_review"])
        self.assertIn("cluster_contamination_review", rows[0]["material_review_reasons"])

    def test_t20_cheap_cluster_without_external_reference_remains_unresolved(self):
        rows = [sale_row(i, price=123000, area_sqft=1200, project_name="Cheap Project")
                for i in range(1, 6)]
        evaluate(rows)
        self.assertFalse(rows[0]["cluster_review"])
        self.assertEqual(rows[0]["reference_status"], "REFERENCE_INSUFFICIENT")
        self.assertEqual(rows[0]["_hard_flags"], [])
        self.assertFalse(rows[0]["material_review_required"])

    def test_t21_genuine_discounted_unit_can_qualify_with_evidence(self):
        rows = [sale_row(1, price=300000)]
        rows += [sale_row(i, price=600000) for i in range(2, 7)]
        # Independent, separately collected market-reference observations.
        # A material 50% discount cannot be corroborated by its own project
        # cluster alone.
        for offset, project in enumerate(("Reference B", "Reference C", "Reference D")):
            for idx in range(1, 5):
                rows.append(sale_row(
                    100 + offset * 10 + idx, price=600000,
                    project_name=project,
                ))
        # Independent low-price observations corroborate that the discount is
        # an observable market price rather than a one-off typo.
        for offset, project in enumerate(("Low Market A", "Low Market B",
                                          "Low Market C")):
            rows.append(sale_row(
                200 + offset, price=300000, project_name=project,
            ))
        evaluate(rows)
        self.assertFalse(rows[0]["_hard_flags"])
        self.assertFalse(rows[0]["material_review_required"])
        self.assertTrue(rows[0]["investment_data_eligible"])

    def test_t22_confirmed_auction_not_in_reference_population(self):
        rows = [sale_row(1, listing_title="Bank Lelong Auction")]
        rows += [sale_row(i) for i in range(2, 8)]
        evaluate(rows)
        self.assertIn("auction_confirmed", rows[0]["_hard_flags"])
        subject = rows[1]
        self.assertNotIn("unit-1", subject.get("comp_unit_ids", ""))
        self.assertNotIn("1", [part for part in subject["comp_listing_ids"].split("; ") if part])

    def test_t23_marketing_phrases_do_not_cause_hard_rejection(self):
        for title in ("Not an auction", "Urgent sale", "Below market value"):
            rows = [sale_row(1, listing_title=title)] + project_rows(5, start=2)
            evaluate(rows)
            self.assertEqual(rows[0]["_hard_flags"], [], title)
            self.assertEqual(rows[0]["credibility_eligible"], "yes", title)

    def test_t24_whole_unit_description_not_misclassified(self):
        rows = [sale_row(
            1, listing_title="Master room with attached bathroom",
            listing_description="Selling RM600k, booking fee RM5k",
        )] + project_rows(5, start=2)
        evaluate(rows)
        self.assertNotIn("room_or_partial", rows[0]["_hard_flags"])
        self.assertNotIn("bait_price", rows[0]["_hard_flags"])

    def test_t25_bait_listing_absent_from_final_reference(self):
        rows = [
            sale_row(1, listing_title="RM 300K Booking Fee Only", price=300000,
                     price_semantic_type="BOOKING_FEE",
                     price_semantic_status="INVALID"),
        ]
        rows += [sale_row(i, price=600000) for i in range(2, 8)]
        evaluate(rows)
        subject = rows[1]
        self.assertIn("bait_price", rows[0]["_hard_flags"])
        self.assertNotIn("unit-1", subject.get("comp_unit_ids", ""))

    def test_t26_input_order_does_not_change_decisions(self):
        base = [sale_row(i, price=(123000 if i == 1 else 600000)) for i in range(1, 8)]
        base.append(sale_row(20, listing_title="Bank Lelong Auction"))
        base.append(sale_row(21, price=300000,
                             price_semantic_type="BOOKING_FEE",
                             price_semantic_status="INVALID"))
        first = copy.deepcopy(base)
        second = copy.deepcopy(list(reversed(base)))
        evaluate(first)
        evaluate(second)
        fields = (
            "canonical_unit_id", "credibility_score", "risk_level",
            "credibility_eligible", "comparable_count", "comparable_price",
            "price_anomaly_pct", "reference_basis", "material_review_required",
            "investment_data_eligible", "project_rank_eligible",
            "eligibility_reasons", "_hard_flags",
        )
        by_id_first = {r["listing_id"]: {f: r.get(f) for f in fields} for r in first}
        by_id_second = {r["listing_id"]: {f: r.get(f) for f in fields} for r in second}
        self.assertEqual(by_id_first, by_id_second)


class RentMatchingV31Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "rent.db")
        rp.create_rent_cache_schema(self.db)
        self.now = datetime(2026, 12, 16, tzinfo=timezone.utc)

    def tearDown(self):
        self.tmp.cleanup()

    def _project(self, listings, name="Test Project", project_id=None, state="Selangor"):
        project_id = project_id or identity.canonical_project_id(name, state)
        rp.replace_project_rents(
            self.db, name, listings, canonical_project_id=project_id,
            state=state, searched_at=NOW_ISO, config=CONFIG,
        )
        lookup = rp.RentLookup(self.db, config=CONFIG, now=self.now)
        return lookup, project_id

    def _lookup(self, project_id, bedrooms, area):
        lookup = rp.RentLookup(self.db, config=CONFIG, now=self.now)
        return lookup.lookup_compatible(
            "Test Project", bedrooms, area, canonical_project_id=project_id,
            property_type="Condominium", layout_type="standard",
            config=CONFIG, now=self.now,
        )

    def test_t27_trx_singleton_cannot_qualify_4br_sale_units(self):
        project_id = identity.canonical_project_id("TRX Residences", "Kuala Lumpur")
        self._project(
            [rent_item(1, "TRX Residences", 45000, 4, 3000,
                       region="Kuala Lumpur", project_id=project_id)],
            "TRX Residences", project_id, "Kuala Lumpur",
        )
        for area in (1184, 1500, 1650):
            result = self._lookup(project_id, 4, area)
            self.assertIsNone(result["monthly_rent"])
            self.assertEqual(result["rent_confidence"], "none")

    def test_t28_sunway_1br_cannot_borrow_larger_rentals(self):
        project_id = identity.canonical_project_id("Sunway Geo Residence", "Selangor")
        listings = []
        for i, (beds, area, rent) in enumerate(
            [(2, 900, 5000), (2, 958, 5200), (3, 1119, 6300), (4, 1496, 8000)] * 2
        ):
            listings.append(rent_item(
                i + 1, "Sunway Geo Residence", rent, beds, area,
                project_id=project_id,
            ))
        self._project(listings, "Sunway Geo Residence", project_id)
        result = self._lookup(project_id, 1, 598)
        self.assertIsNone(result["monthly_rent"])
        self.assertEqual(result["rent_confidence"], "none")

    def test_t29_three_independent_compatible_rentals_are_medium(self):
        listings = [rent_item(i, rent=3000 + i * 50) for i in range(1, 4)]
        lookup, project_id = self._project(listings)
        result = self._lookup(project_id, 3, 900)
        self.assertEqual(result["rent_confidence"], "medium")
        self.assertTrue(result["rent_estimate_eligible"])
        self.assertIsNotNone(result["monthly_rent"])

    def test_t30_five_independent_compatible_rentals_are_high(self):
        listings = [rent_item(i, rent=3000 + i * 50) for i in range(1, 6)]
        lookup, project_id = self._project(listings)
        result = self._lookup(project_id, 3, 900)
        self.assertEqual(result["rent_confidence"], "high")
        self.assertEqual(result["independent_rent_count"], 5)

    def test_t31_five_duplicate_ads_for_one_unit_do_not_produce_high(self):
        listings = [
            rent_item(i, rent=3000, canonical_rent_unit_id="same-unit")
            for i in range(1, 6)
        ]
        lookup, project_id = self._project(listings)
        result = self._lookup(project_id, 3, 900)
        self.assertEqual(result["independent_rent_count"], 1)
        self.assertEqual(result["compatible_rent_count"], 5)
        self.assertEqual(result["rent_confidence"], "indicative")
        self.assertIsNone(result["monthly_rent"])

    def test_t32_project_wide_rentals_with_zero_compatible_produce_none(self):
        listings = [rent_item(i, rent=3000, bedrooms=2, area=850) for i in range(1, 21)]
        lookup, project_id = self._project(listings)
        result = self._lookup(project_id, 4, 1500)
        self.assertEqual(result["independent_rent_count"], 0)
        self.assertIsNone(result["monthly_rent"])
        self.assertEqual(result["rent_confidence"], "none")

    def test_t33_room_short_term_and_ambiguous_frequency_are_excluded(self):
        valid = [rent_item(i) for i in range(1, 5)]
        excluded = [
            rent_item(20, whole_unit_status="room_or_partial"),
            rent_item(21, rental_frequency="short_term"),
            rent_item(22, rental_frequency="unknown"),
        ]
        lookup, project_id = self._project(valid + excluded)
        result = self._lookup(project_id, 3, 900)
        self.assertEqual(result["independent_rent_count"], 4)
        self.assertIn("CONFIRMED_ROOM_OR_PARTIAL_RENT", result["rent_exclusion_reason"])
        self.assertIn("RENT_FREQUENCY_UNKNOWN", result["rent_exclusion_reason"])
        self.assertIn("RENT_FREQUENCY_NOT_MONTHLY", result["rent_exclusion_reason"])

    def test_t34_expired_rent_cache_remains_auditable_but_not_used(self):
        old = iso(days_ago=60)
        listings = [rent_item(i, observed_at=old) for i in range(1, 6)]
        lookup, project_id = self._project(listings, name="Old Project")
        result = self._lookup(project_id, 3, 900)
        self.assertIsNone(result["monthly_rent"])
        self.assertEqual(result["independent_rent_count"], 0)
        conn = sqlite3.connect(self.db)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM rent_observations WHERE observed_at = ?",
                (old,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 5)

    def test_t35_haircut_applied_exactly_once(self):
        listings = [rent_item(i, rent=3000) for i in range(1, 6)]
        lookup, project_id = self._project(listings)
        result = self._lookup(project_id, 3, 900)
        self.assertEqual(result["raw_median_asking_rent"], 3000.0)
        self.assertEqual(result["estimated_contract_rent"], 2850.0)
        self.assertEqual(result["monthly_rent"], 2850.0)
        self.assertEqual(result["rent_haircut_pct"], 5.0)

    def test_t36_area_tolerance_is_inclusive_at_twenty_percent(self):
        listings = [
            rent_item(1, area=800), rent_item(2, area=1200),
            rent_item(3, area=799), rent_item(4, area=1201),
            rent_item(5, area=900),
        ]
        lookup, project_id = self._project(listings)
        result = self._lookup(project_id, 3, 1000)
        self.assertEqual(result["independent_rent_count"], 3)
        self.assertEqual(result["compatible_rent_count"], 3)


class ProjectQualificationV31Tests(unittest.TestCase):
    def _build(self, rows, rent_counts=None):
        return project_ranking.build_current_project_metrics(
            rows, CONFIG, rent_counts or {}, "2026-12-16",
        )

    def test_t37_unchecked_ads_do_not_qualify_default_ranking(self):
        rows = project_rows(5)
        for row in rows:
            row.update({
                "detail_fields_matched": False, "detail_fetched_at": "",
                "evidence_level": "SEARCH_CARD_ONLY",
                "verification_freshness_status": "NOT_CHECKED",
                "listing_status": "",
            })
        projects = self._build(rows)
        self.assertEqual(projects[0]["Ranking Category"], "INSUFFICIENT_EVIDENCE")
        self.assertIn(
            "no_project_rank_eligible_sale_units",
            projects[0]["Qualification Reasons"],
        )

    def test_t38_one_active_four_unchecked_do_not_qualify(self):
        rows = project_rows(5)
        for row in rows[1:]:
            row.update({
                "detail_fields_matched": False, "detail_fetched_at": "",
                "evidence_level": "SEARCH_CARD_ONLY",
                "verification_freshness_status": "NOT_CHECKED",
                "listing_status": "",
            })
        projects = self._build(rows)
        self.assertFalse(projects[0]["_qualified_current"])
        self.assertIn(
            "qualified_sale_units_below_5", projects[0]["Qualification Reasons"],
        )

    def test_t39_agent_concentration_applied_before_final_minimum(self):
        rows = project_rows(5)
        for row in rows:
            row["agent_identifier"] = "Same Agent"
            row["listing_agent"] = "Same Agent"
        projects = self._build(rows)
        self.assertFalse(projects[0]["_qualified_current"])
        self.assertIn(
            "units_after_agent_control_below_5",
            projects[0]["Qualification Reasons"],
        )

    def test_t40_unknown_agents_do_not_count_as_known_independent(self):
        rows = project_rows(5)
        for row in rows:
            row["agent_identifier"] = ""
            row["listing_agent"] = ""
        projects = self._build(rows)
        self.assertEqual(projects[0]["Known Agent Count"], 0)
        self.assertFalse(projects[0]["_qualified_current"])
        self.assertIn(
            "known_independent_agents_below_3",
            projects[0]["Qualification Reasons"],
        )

    def test_t41_mixed_bedrooms_are_separate_segments(self):
        rows = [
            sale_row(i, bedrooms=2, area_sqft=900, price=300000)
            for i in range(1, 6)
        ]
        rows += [
            sale_row(i, bedrooms=3, area_sqft=1100, price=600000)
            for i in range(6, 11)
        ]
        segments = project_ranking.build_segment_metrics(
            rows, CONFIG, "2026-12-16",
        )
        keys = {row["Segment Key"] for row in segments}
        self.assertEqual(len(keys), 2)
        self.assertTrue(all(row.get("Ranking Category") == "QUALIFIED_WEALTH_BUILDING"
                            for row in segments))
        projects = self._build(rows)
        self.assertIn(projects[0]["Typical Asking Price"], {300000, 600000})
        self.assertEqual(projects[0]["Other Qualifying Segments"], 1)

    def test_t42_low_confidence_rents_cannot_qualify(self):
        rows = project_rows(5)
        for row in rows:
            row["rent_confidence"] = "low"
            row["rent_estimate_eligible"] = False
        projects = self._build(rows)
        self.assertFalse(projects[0]["_qualified_current"])

    def test_t43_unit_yield_cap_prevents_five_unit_qualification(self):
        yields = [5, 6, 7, 60, 80]
        rows = [sale_row(i + 1, gross_yield_pct=value)
                for i, value in enumerate(yields)]
        projects = self._build(rows)
        self.assertFalse(projects[0]["_qualified_current"])
        self.assertEqual(projects[0]["Unique Credible Sale Units"], 3)
        self.assertIn(
            "qualified_sale_units_below_5", projects[0]["Qualification Reasons"],
        )

    def test_t44_negative_net_worth_units_remain_in_sample(self):
        rows = project_rows(5, net_worth_monthly=-100)
        projects = self._build(rows)
        self.assertEqual(projects[0]["Units Used for Medians"], 5)
        self.assertEqual(
            projects[0]["Median Monthly Net Worth Improvement (First 5 Years)"],
            -100,
        )
        self.assertEqual(projects[0]["Positive Net Worth Improvement Rate (%)"], 0.0)

    def test_t45_unattractive_project_is_diagnostic_not_wealth_ranking(self):
        rows = project_rows(5, net_worth_monthly=-100)
        projects = self._build(rows)
        project = projects[0]
        self.assertEqual(project["Ranking Category"], "DATA_QUALIFIED_UNATTRACTIVE")
        self.assertFalse(project["_qualified_current"])
        projects = project_ranking.apply_history_to_projects(
            projects, [], CONFIG, "2026-12",
        )
        ranked = project_ranking.rank_project_rows(projects)
        self.assertIsNone(ranked[0]["Rank"])
        self.assertEqual(ranked[0]["Ranking Status"], "UNRANKED_UNATTRACTIVE")

    def test_t46_zero_qualified_units_remain_visible_with_reasons(self):
        rows = project_rows(5)
        for row in rows:
            row["evidence_level"] = "SEARCH_CARD_ONLY"
            row["detail_fields_matched"] = False
            row["detail_fetched_at"] = ""
            row["verification_freshness_status"] = "NOT_CHECKED"
        projects = self._build(rows)
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0]["Ranking Status"], "UNRANKED")
        self.assertIn(
            "no_project_rank_eligible_sale_units",
            projects[0]["Qualification Reasons"],
        )
        self.assertEqual(projects[0]["Representative Listing URL"], "")

    def test_t47_representative_not_highest_return_outlier(self):
        rows = project_rows(5)
        rows[2]["price"] = 2_000_000
        rows[2]["psf"] = 2222.22
        rows[2]["url"] = "https://example.test/outlier"
        rows[2]["adjusted_score"] = 99
        projects = self._build(rows)
        self.assertNotEqual(
            projects[0]["Representative Listing URL"], "https://example.test/outlier",
        )

    def test_t48_all_ranking_empty_outputs_are_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "projects.csv"
            scraper.write_csv([], path, project_ranking.PROJECT_COLUMNS)
            self.assertTrue(path.exists())
            with open(path, newline="", encoding="utf-8") as handle:
                header = next(csv.reader(handle))
            self.assertEqual(header, project_ranking.PROJECT_COLUMNS)
            workbook = Path(tmp) / "empty.xlsx"
            self.assertTrue(excel_export.export_workbook(
                workbook,
                [("Best Projects", [], project_ranking.BEST_PROJECT_VISIBLE_COLUMNS)],
            ))
            self.assertTrue(workbook.exists())


class VerificationV31Tests(unittest.TestCase):
    def test_t49_http_forbidden_captcha_timeout_are_check_failed(self):
        detail = verification.extract_listing_detail(
            "<html>blocked</html>",
            url="https://www.propertyguru.com.my/property-listing/x",
            final_url="https://www.propertyguru.com.my/property-listing/x",
            listing_id=1, http_status=403,
        )
        self.assertEqual(detail["status"], "fetch_failed")
        row = sale_row(1)
        verification.apply_detail_results([row], {"1": detail})
        self.assertEqual(row["verification_freshness_status"], "CHECK_FAILED")

        class Response:
            status_code = 200
            url = "https://www.propertyguru.com.my/property-listing/1"
            text = "<html>captcha</html>"

        class FakeScraper:
            def get(self, url, timeout=30):
                return Response()

        live = scraper.verify_listing_live(Response.url, 1, FakeScraper())
        self.assertEqual(live["status"], "check_failed")

        class TimeoutScraper:
            def get(self, url, timeout=30):
                raise TimeoutError("timeout")

        live = scraper.verify_listing_live(Response.url, 1, TimeoutScraper())
        self.assertEqual(live["status"], "check_failed")

    def test_t50_fresh_cached_verification_reused_without_timestamp_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "history.db")
            history.create_history_schema(db)
            detail = {
                "listing_id": 1, "title": "Test", "status": "active",
                "fetched_at": iso(days_ago=1), "price": 600000,
                "floor_area": 900, "bedrooms": 3, "listing_type": "SALE",
                "property_name": "Test Project",
                "content_hash": "hash", "url": "https://example.test/1",
            }
            history.upsert_detail(db, detail)
            rows = [sale_row(1)]
            restored = verification.restore_cached_details(rows, db, CONFIG)
            self.assertIn("1", restored)
            self.assertEqual(rows[0]["detail_fetched_at"], detail["fetched_at"])

    def test_t51_expired_cached_verification_does_not_qualify(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "history.db")
            history.create_history_schema(db)
            detail = {
                "listing_id": 1, "title": "Test", "status": "active",
                "fetched_at": iso(days_ago=60), "price": 600000,
                "floor_area": 900, "bedrooms": 3, "listing_type": "SALE",
                "property_name": "Test Project", "content_hash": "old",
                "url": "https://example.test/1",
            }
            history.upsert_detail(db, detail)
            rows = [sale_row(1, detail_fetched_at="", detail_fields_matched=False,
                             evidence_level="SEARCH_CARD_ONLY",
                             verification_freshness_status="NOT_CHECKED")]
            restored = verification.restore_cached_details(rows, db, CONFIG)
            self.assertEqual(restored, {})
            evidence.qualify_row(rows[0], CONFIG)
            self.assertFalse(rows[0]["investment_data_eligible"])

    def test_t52_fresh_detail_confirms_only_the_specific_listing(self):
        row = sale_row(1, sale_scraped_at=iso(days_ago=200),
                       detail_fetched_at=iso(days_ago=1))
        self.assertEqual(
            evidence.effective_sale_observation(row, CONFIG), row["detail_fetched_at"],
        )
        self.assertEqual(row["sale_scraped_at"], iso(days_ago=200))

    def test_t53_ai_real_cannot_overwrite_price_without_detail_evidence(self):
        row = sale_row(1)
        result = {
            "classification": "REAL", "confidence": 0.99,
            "detected_red_flags": [], "evidence": ["AI says so"],
            "corrected_price_if_supported": 500000,
            "source_urls": ["https://example.test/1"],
            "recommended_action": "PROCEED", "_meta": {"called": True},
        }
        valid, reason = verification.validate_price_correction(
            row, result, None, CONFIG,
        )
        self.assertFalse(valid)
        self.assertEqual(reason, "auto_apply_disabled")
        verification.apply_ai_result(row, result, CONFIG)
        self.assertEqual(row["price"], 600000)
        self.assertEqual(row["proposed_price"], 500000)
        self.assertEqual(row["proposed_price_status"], "AI_PROPOSED_UNVERIFIED")

    def test_t54_accepted_price_correction_recomputes_dependent_fields(self):
        row = sale_row(1)
        before_psf = row["psf"]
        self.assertTrue(v3_pipeline.apply_reliable_ai_price(
            row, CONFIG, new_price=500000,
        ))
        self.assertEqual(row["price"], 500000)
        self.assertNotEqual(row["psf"], before_psf)
        self.assertIsNotNone(row["net_worth_monthly"])
        self.assertEqual(row["loan_amount"], 450000)
        self.assertEqual(row["price_corrected_by_ai"], "yes")

    def test_t55_ai_failure_preserves_deterministic_decisions(self):
        row = sale_row(1)
        row["verification_status"] = "DETERMINISTIC_ONLY"
        result = {"error": "api_error", "classification": "UNVERIFIED",
                  "confidence": 0.0, "detected_red_flags": [], "evidence": [],
                  "corrected_price_if_supported": None, "source_urls": [],
                  "recommended_action": "MANUAL_VERIFY", "_meta": {"called": False}}
        verification.apply_ai_result(row, result, CONFIG)
        self.assertEqual(row["verification_status"], "DETERMINISTIC_ONLY")
        self.assertEqual(row["price"], 600000)
        self.assertEqual(row["ai_classification"], "UNVERIFIED")


class PipelineV31Tests(unittest.TestCase):
    def test_t56_final_exports_share_the_same_evidence_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_db = str(Path(tmp) / "state.db")
            rent_db = str(Path(tmp) / "rent.db")
            history_db = str(Path(tmp) / "history.db")
            rows = [sale_row(i, monthly_rent=6000) for i in range(1, 7)]
            result = v3_pipeline.process_v3(
                rows, [], CONFIG, state_db=state_db, rent_db=rent_db,
                history_db=history_db, scraper=None, rescore_only=True,
                run_id="run-1", snapshot_date="2026-12-16",
                started_at=NOW_ISO, mode="full",
            )
            by_id = {str(row["listing_id"]): row for row in result["scored"]}
            audit_by_id = {
                str(row["listing_id"]): row
                for row in result["verification_audit_rows"]
            }
            integrity_by_id = {
                str(row["listing_id"]): row
                for row in result["data_integrity_rows"]
            }
            for listing_id, row in by_id.items():
                self.assertEqual(
                    audit_by_id[listing_id]["investment_data_eligible"],
                    row["investment_data_eligible"],
                )
                self.assertEqual(
                    audit_by_id[listing_id]["net_worth_monthly"],
                    row["net_worth_monthly"],
                )
                self.assertEqual(
                    integrity_by_id[listing_id]["investment_data_eligible"],
                    row["investment_data_eligible"],
                )
            self.assertEqual(
                len(result["rental_match_audit_rows"]), len(result["scored"]),
            )
            self.assertTrue(result["segment_rows"])
            self.assertTrue(result["project_rows"])
            for row in result["shortlist"]:
                self.assertEqual(row["default_shortlist_eligible"], "yes")
                self.assertIn(row, result["scored"])

    def test_t57_rescore_only_does_not_create_network_scraper(self):
        fake_result = {
            "scored": [], "unscored": [], "shortlist": [],
            "project_rows": [], "segment_rows": [],
            "project_history_rows": [], "verification_audit_rows": [],
            "suspicious_rows": [], "data_integrity_rows": [],
            "market_reference_rows": [], "rental_match_audit_rows": [],
            "opportunity_watchlist_rows": [], "detail_counts": {},
            "run_id": "r", "snapshot_date": "2026-12-16",
            "default_shortlist_eligible": 0, "project_ranked": 0,
            "project_provisional": 0,
        }
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(scraper, "load_config", return_value=CONFIG), \
                mock.patch.object(
                    scraper.cloudscraper, "create_scraper",
                    side_effect=AssertionError("network scraper must not be created"),
                ), \
                mock.patch.object(scraper, "calculate_all_metrics", return_value=([], [])), \
                mock.patch.object(
                    scraper.v3_pipeline, "process_v3", return_value=fake_result,
                ), \
                mock.patch.object(scraper, "write_csv", return_value=None), \
                mock.patch.object(scraper.excel_export, "export_workbook", return_value=False), \
                mock.patch.object(scraper, "write_rent_listings_csv", return_value=0), \
                mock.patch.object(scraper, "write_area_progress_csv", return_value=None), \
                mock.patch.object(scraper, "write_run_metadata", return_value=None), \
                mock.patch.object(
                    scraper.evidence_recovery, "write_recovery_artifacts",
                    return_value={"summary": {}, "recovery_rows": []},
                ), \
                mock.patch.object(
                    scraper.evidence_recovery, "write_reference_source_artifacts",
                    return_value={"summary": {}, "rows": []},
                ), \
                mock.patch.object(scraper, "print_summary", return_value=None), \
                mock.patch.object(scraper, "create_state_schema", return_value=None), \
                mock.patch.object(
                    scraper.rp, "create_rent_cache_schema", return_value=None,
                ), \
                mock.patch.object(scraper, "collect_unique_projects", return_value=[]):
                scraper.run_scraper(rescore_only=True)


class RoundingV31Tests(unittest.TestCase):
    def test_t70_export_rounding_does_not_change_score_tie_breaks(self):
        def project(nw_raw):
            return {
                "Ranking Category": "QUALIFIED_WEALTH_BUILDING",
                "_qualified_current": True,
                "Units Used for Medians": 5,
                "Unique Compatible Rental Units": 5,
                "Known Agent Count": 3,
                "Active Detail Confirmed Units": 5,
                "Historical Consistency Score": None,
                "_metrics_raw": {
                    "median_net_worth_5y": nw_raw,
                    "lower_quartile_net_worth": nw_raw,
                    "median_net_monthly_cash_flow": 100,
                    "median_net_yield": 2.0,
                    "median_stress_dscr": 1.1,
                },
            }

        a = project_ranking._project_investment_score(project(100.001), CONFIG)[0]
        b = project_ranking._project_investment_score(project(100.000), CONFIG)[0]
        self.assertNotEqual(a, b)
        self.assertEqual(
            round(100.001, 2), round(100.000, 2),
        )


class FinancialV31Tests(unittest.TestCase):
    BASE = dict(
        monthly_rent=3000,
        monthly_operating_costs=880,
        monthly_vacancy=250,
        loan_amount=450000,
        annual_rate_pct=4.1,
        tenure_years=35,
        acquisition_costs=30000,
        renovation_cost=20000,
        owner_marginal_tax_percent=25,
        months=60,
        purchase_price=600000,
        monthly_sinking_fund=0,
    )

    def test_t58_each_month_mortgage_equals_interest_plus_principal(self):
        result = nw.estimate_five_year_net_worth(**self.BASE)
        for interest, principal, payment in zip(
            result["monthly_interest_series"],
            result["monthly_principal_series"],
            result["monthly_payment_series"],
        ):
            self.assertAlmostEqual(payment, interest + principal, places=6)

    def test_t59_principal_sum_reconciles_to_balance_reduction(self):
        result = nw.estimate_five_year_net_worth(**self.BASE)
        self.assertAlmostEqual(
            sum(result["monthly_principal_series"]),
            450000 - result["outstanding_loan_after_5y"],
            places=2,
        )

    def test_t60_wealth_creation_identity_each_month(self):
        result = nw.estimate_five_year_net_worth(**self.BASE)
        monthly_capex = (
            self.BASE["acquisition_costs"] + self.BASE["renovation_cost"]
        ) / 60
        for after_tax, principal, wealth in zip(
            result["monthly_after_tax_cash_flow_series"],
            result["monthly_principal_series"],
            result["monthly_wealth_creation_series"],
        ):
            self.assertAlmostEqual(
                wealth, after_tax + principal - monthly_capex, places=6,
            )

    def test_t61_legacy_cash_flow_bridge_includes_sinking_fund(self):
        inputs = dict(self.BASE, monthly_sinking_fund=25)
        result = nw.estimate_five_year_net_worth(**inputs)
        expected = (
            result["legacy_monthly_cash_flow_bridge"]
            + result["average_monthly_principal_5y"]
            - result["monthly_sinking_fund"]
            - result["legacy_average_monthly_rental_tax_5y"]
            - result["monthly_acquisition_renovation_allocation"]
        )
        self.assertAlmostEqual(
            result["legacy_average_monthly_net_worth_improvement"], expected, places=6,
        )

    def test_t62_positive_wealth_with_negative_cash_flow_is_possible(self):
        result = nw.estimate_five_year_net_worth(**dict(
            self.BASE, monthly_rent=2200, monthly_operating_costs=300,
            monthly_vacancy=100, acquisition_costs=0, renovation_cost=0,
        ))
        self.assertGreater(result["average_monthly_wealth_creation_5y"], 0)
        self.assertLess(result["recurring_after_tax_cash_flow"], 0)

    def test_t63_down_payment_is_not_an_expense_or_gain(self):
        without_down = nw.estimate_five_year_net_worth(**dict(
            self.BASE, purchase_price=450000,
        ))
        with_down = nw.estimate_five_year_net_worth(**self.BASE)
        self.assertAlmostEqual(
            without_down["average_monthly_wealth_creation_5y"],
            with_down["average_monthly_wealth_creation_5y"], places=6,
        )
        self.assertGreater(with_down["down_payment"], 0)

    def test_t64_zero_rate_zero_loan_and_early_payoff_reconcile(self):
        zero_rate = nw.estimate_five_year_net_worth(**dict(
            self.BASE, annual_rate_pct=0, loan_amount=0,
        ))
        self.assertEqual(zero_rate["total_interest"], 0)
        self.assertEqual(zero_rate["outstanding_loan_after_5y"], 0)
        short = nw.estimate_five_year_net_worth(**dict(
            self.BASE, tenure_years=2,
        ))
        self.assertEqual(short["outstanding_loan_after_5y"], 0)
        self.assertAlmostEqual(
            sum(short["monthly_principal_series"]), 450000, places=2,
        )

    def test_t65_tax_cannot_be_negative(self):
        result = nw.estimate_five_year_net_worth(**dict(
            self.BASE, monthly_rent=500, monthly_operating_costs=900,
            monthly_vacancy=100,
        ))
        self.assertEqual(result["total_rental_tax"], 0)
        self.assertTrue(all(tax >= 0 for tax in result["monthly_tax_series"]))

    def test_t66_expected_collected_rent_reduces_receipts_once(self):
        legacy = nw.estimate_five_year_net_worth(**dict(
            self.BASE, tax_model=nw.TAX_MODEL_LEGACY,
        ))
        expected = nw.estimate_five_year_net_worth(**dict(
            self.BASE, tax_model=nw.TAX_MODEL_EXPECTED,
        ))
        self.assertEqual(expected["monthly_expected_collected_rent"], 2750.0)
        self.assertEqual(expected["monthly_operating_costs_used"], 630.0)
        self.assertLess(expected["total_rental_tax"], legacy["total_rental_tax"])
        self.assertAlmostEqual(
            expected["average_monthly_wealth_creation_5y"]
            - legacy["average_monthly_wealth_creation_5y"],
            legacy["total_rental_tax"] / 60 - expected["total_rental_tax"] / 60,
            places=6,
        )

    def test_t67_legacy_mode_reproduces_old_tax_behaviour(self):
        result = nw.estimate_five_year_net_worth(**dict(
            self.BASE, tax_model=nw.TAX_MODEL_LEGACY, annual_rate_pct=0,
        ))
        self.assertAlmostEqual(result["total_rental_tax"], 35550.0)
        self.assertAlmostEqual(
            result["average_monthly_net_worth_improvement"], 694.1666666667,
            places=4,
        )

    def test_t68_acquisition_and_renovation_allocations_reconcile(self):
        result = nw.estimate_five_year_net_worth(**self.BASE)
        self.assertAlmostEqual(
            result["monthly_acquisition_renovation_allocation"] * 60,
            result["total_capex"],
            places=6,
        )
        self.assertLess(result["wealth_creation_reconciliation_residual"], 0.01)

    def test_t69_non_finite_inputs_fail_safely(self):
        for key, value in (
            ("monthly_rent", float("nan")),
            ("loan_amount", float("inf")),
            ("monthly_operating_costs", float("-inf")),
        ):
            with self.assertRaises(ValueError):
                nw.estimate_five_year_net_worth(**dict(self.BASE, **{key: value}))


class HistoryV31Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "history.db")
        history.create_history_schema(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _save(self, run_id, date, mode="full", qualifying=None):
        history.save_run(
            self.db, run_id=run_id, snapshot_date=date,
            rows=[sale_row(1)], project_rows=[self._project_row()],
            segment_rows=[], mode=mode, completed=True,
            sale_source_watermark="2026-05-19", rent_source_watermark="2026-12-16",
            qualifying_history_observation=qualifying,
        )

    def _project_row(self):
        return {
            "canonical_project_id": "selangor::test-project",
            "project_name": "Test Project",
            "Segment Key": "seg-a",
            "Median Monthly Net Worth Improvement (First 5 Years)": 100,
            "Median Net Monthly Cash Flow": 100,
            "Median Net Yield (%)": 2.0,
            "Median Cash-on-Cash ROI (%)": 4.0,
            "Median Gross Yield (%)": 5.0,
            "Unique Credible Sale Units": 5,
            "Unique Rental Comparables": 5,
            "Independent Agent Count": 3,
            "Suspicious Listing Rate (%)": 0,
            "Project Credibility Score": 90,
            "Rank": 1,
            "Project Investment Score": 60,
            "Ranking Confidence": "PROVISIONAL",
            "Ranking Category": "QUALIFIED_WEALTH_BUILDING",
            "metrics_json": "",
        }

    def test_t71_repeated_rescores_are_not_three_observation_months(self):
        for idx, date in enumerate(("2026-10-16", "2026-11-16", "2026-12-16")):
            self._save(f"rescore-{idx}", date, mode="rescore")
        self.assertEqual(history.project_history(self.db, qualifying_only=True), [])
        self.assertEqual(len(history.latest_completed_runs_by_month(
            self.db, qualifying_only=True,
        )), 0)

    def test_t72_one_month_does_not_qualify_history(self):
        self._save("run-1", "2026-12-16", mode="full")
        rows = history.project_history(self.db, qualifying_only=True)
        self.assertEqual(len(rows), 1)
        result = project_ranking.historical_consistency([100], CONFIG)
        self.assertIsNone(result["score"])
        self.assertEqual(result["months"], 1)

    def test_t73_unqualified_historical_rows_do_not_contribute(self):
        previous = [{
            "canonical_project_id": "selangor::test-project",
            "snapshot_month": "2026-11",
            "qualifying_history_observation": 1,
            "metrics_json": json.dumps({
                "Segment Key": "seg-a",
                "Ranking Category": "INSUFFICIENT_EVIDENCE",
                "median_net_worth_5y": 100,
            }),
        }]
        projects = [{
            "canonical_project_id": "selangor::test-project",
            "Project Name": "Test Project",
            "Segment Key": "seg-a",
            "Ranking Category": "QUALIFIED_WEALTH_BUILDING",
            "_qualified_current": True,
            "_metrics_raw": {"median_net_worth_5y": 100},
            "Ranking Category": "QUALIFIED_WEALTH_BUILDING",
        }]
        out = project_ranking.apply_history_to_projects(
            projects, previous, CONFIG, "2026-12",
        )
        self.assertEqual(out[0]["Historical Months Observed"], 1)

    def test_t74_segments_do_not_share_historical_series(self):
        previous = [{
            "canonical_project_id": "selangor::test-project",
            "snapshot_month": "2026-11",
            "qualifying_history_observation": 1,
            "metrics_json": json.dumps({
                "Segment Key": "seg-a",
                "Ranking Category": "QUALIFIED_WEALTH_BUILDING",
                "median_net_worth_5y": 100,
            }),
        }]
        base = {
            "canonical_project_id": "selangor::test-project",
            "Project Name": "Test Project",
            "Ranking Category": "QUALIFIED_WEALTH_BUILDING",
            "_qualified_current": True,
            "_metrics_raw": {"median_net_worth_5y": 100},
        }
        a = dict(base, **{"Segment Key": "seg-a"})
        b = dict(base, **{"Segment Key": "seg-b"})
        out = project_ranking.apply_history_to_projects(
            [a, b], previous, CONFIG, "2026-12",
        )
        self.assertEqual(out[0]["Historical Months Observed"], 2)
        self.assertEqual(out[1]["Historical Months Observed"], 1)

    def test_t75_incompatible_historical_model_versions_are_excluded(self):
        previous = [{
            "canonical_project_id": "selangor::test-project",
            "snapshot_month": "2026-11",
            "qualifying_history_observation": 1,
            "financial_model_version": "3.0",
            "metrics_json": json.dumps({
                "Segment Key": "seg-a",
                "Ranking Category": "QUALIFIED_WEALTH_BUILDING",
                "median_net_worth_5y": 100,
                "financial_model_version": "3.0",
            }),
        }]
        project = {
            "canonical_project_id": "selangor::test-project",
            "Project Name": "Test Project",
            "Segment Key": "seg-a",
            "Ranking Category": "QUALIFIED_WEALTH_BUILDING",
            "_qualified_current": True,
            "_metrics_raw": {"median_net_worth_5y": 100},
            "financial_model_version": "3.1",
            "data_quality_version": "3.1",
        }
        out = project_ranking.apply_history_to_projects(
            [project], previous, CONFIG, "2026-12",
        )
        self.assertEqual(out[0]["Historical Months Observed"], 1)

    def test_t76_capped_search_does_not_purge_unseen_listings(self):
        state_db = str(Path(self.tmp.name) / "state.db")
        scraper.create_state_schema(state_db)
        scraper.upsert_sale_listings(
            state_db,
            [{
                "listing_id": 1, "listing_url": "u1", "project_name": "Old",
                "price": 500000, "area_sqft": 900, "bedrooms": 3,
                "state": "Selangor", "area_name": "Test",
            }],
            scraped_at=iso(days_ago=200),
        )
        with mock.patch.object(
            scraper, "scrape_sale_page", return_value=([], 10, 1, 100),
        ), mock.patch.object(scraper.time, "sleep", return_value=None):
            scraper.scrape_sale_area(
                "Selangor", "Test", None, CONFIG, object(), state_db,
                resume=False,
            )
        conn = sqlite3.connect(state_db)
        try:
            remaining = conn.execute(
                "SELECT COUNT(*) FROM sale_listings WHERE listing_id = 1"
            ).fetchone()[0]
            state = conn.execute(
                "SELECT completed, coverage_status FROM scrape_state "
                "WHERE state='Selangor' AND area_name='Test' AND listing_type='sale'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(remaining, 1)
        self.assertEqual(state[0], 0)
        self.assertEqual(state[1], "CAPPED")

    def test_t77_v2_rent_migration_is_idempotent_and_preserves_raw(self):
        db = str(Path(self.tmp.name) / "legacy-rent.db")
        conn = sqlite3.connect(db)
        conn.executescript("""
            CREATE TABLE rent_project_listings (
                listing_id INTEGER PRIMARY KEY, project_name TEXT NOT NULL,
                project_title TEXT, rent REAL NOT NULL, bedrooms INTEGER,
                bathrooms INTEGER, area_sqft REAL, address TEXT, district TEXT,
                region TEXT, url TEXT, source_query TEXT, scraped_at TEXT NOT NULL
            );
            CREATE TABLE rent_project_stats (
                project_name TEXT PRIMARY KEY, listing_count INTEGER NOT NULL,
                median_rent REAL, median_rent_psf REAL, scraped_at TEXT
            );
            CREATE TABLE rent_project_searches (
                project_name TEXT PRIMARY KEY, searched_at TEXT NOT NULL,
                status TEXT NOT NULL, page_count INTEGER NOT NULL DEFAULT 0,
                result_count INTEGER NOT NULL DEFAULT 0,
                matched_count INTEGER NOT NULL DEFAULT 0, message TEXT
            );
            INSERT INTO rent_project_listings VALUES
                (1, 'Legacy Project', 'Legacy Project', 3000, 3, 2, 900,
                 'x', 'Test', 'Kuala Lumpur', 'u', 'Legacy Project', '2026-05-19');
            INSERT INTO rent_project_stats VALUES
                ('Legacy Project', 1, 3000, 3.33, '2026-05-19');
        """)
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
        conn.close()
        rp.create_rent_cache_schema(db)
        rp.create_rent_cache_schema(db)
        conn = sqlite3.connect(db)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            observation = conn.execute(
                "SELECT rent, whole_unit_status, rental_frequency, "
                "price_semantic_status, evidence_status, source_evidence "
                "FROM rent_observations"
            ).fetchone()
            count = conn.execute("SELECT COUNT(*) FROM rent_observations").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(version, rp.SCHEMA_VERSION)
        self.assertEqual(count, 1)
        self.assertEqual(observation[0], 3000.0)
        self.assertEqual(observation[1], "unknown")
        self.assertEqual(observation[2], "unknown")
        self.assertEqual(observation[3], "UNRESOLVED")
        self.assertEqual(observation[4], "legacy_v2_unverified")
        self.assertEqual(observation[5], "legacy_v2_migration")
        self.assertTrue(any("v2-backup" in p.name for p in Path(self.tmp.name).iterdir()))

    def test_t78_repeated_runs_are_deterministic(self):
        rows_a = [sale_row(i) for i in range(1, 8)]
        rows_b = [sale_row(i) for i in range(1, 8)]
        evaluate(rows_a)
        evaluate(rows_b)
        fields = (
            "credibility_score", "risk_level", "comparable_count",
            "comparable_price", "price_anomaly_pct", "reference_basis",
            "investment_data_eligible", "project_rank_eligible",
            "eligibility_reasons", "_hard_flags",
        )
        self.assertEqual(
            [{f: r.get(f) for f in fields} for r in rows_a],
            [{f: r.get(f) for f in fields} for r in rows_b],
        )


class ConfigV31Tests(unittest.TestCase):
    def test_config_validates_and_has_effective_defaults(self):
        import config_validation
        config_validation.validate_config(CONFIG)
        self.assertFalse(CONFIG["market_reference"]["use_acquisition_price_filter"])
        self.assertFalse(CONFIG["verification"]["ai"]["auto_apply_corrected_price"])
        self.assertEqual(CONFIG["net_worth_5y"]["tax_model"], "expected_collected_rent")
        self.assertEqual(
            CONFIG["project_ranking"]["thresholds"]["min_unit_rent_confidence"],
            "medium",
        )
        self.assertEqual(
            CONFIG["project_ranking"]["thresholds"]["max_unit_gross_yield_pct"], 15,
        )
        self.assertEqual(
            CONFIG["project_ranking"]["thresholds"]["min_independent_agents"], 3,
        )
        self.assertTrue(CONFIG["project_ranking"]["require_live_active"])

    def test_config_rejects_contradictory_thresholds(self):
        import config_validation
        bad = copy.deepcopy(CONFIG)
        bad["market_reference"]["low_cluster_reference_ratio"] = 2.0
        with self.assertRaises(ValueError):
            config_validation.validate_config(bad)
        bad = copy.deepcopy(CONFIG)
        bad["net_worth_5y"]["property_appreciation_percent"] = 5.0
        with self.assertRaises(ValueError):
            config_validation.validate_config(bad)
        bad = copy.deepcopy(CONFIG)
        bad["ranking"]["shortlist"] = {"size": 20}
        with self.assertRaises(ValueError):
            config_validation.validate_config(bad)


if __name__ == "__main__":
    unittest.main()
