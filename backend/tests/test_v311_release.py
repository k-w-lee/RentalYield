#!/usr/bin/env python3
"""v3.1.1 release-gate regression tests (deterministic, offline).

These cover the P0/P1/P2 defects identified by the independent review:
strict detail-field evidence, explicit independent price qualification,
price/area/rental semantics, pilot isolation and budgets, segment-aware
verification, historical observation independence, resume/generation
integrity, continuous size bands, financial/output invariants and
untrusted-text export safety.
"""

from __future__ import annotations

import copy
import csv
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import evidence  # noqa: E402
import excel_export  # noqa: E402
import history  # noqa: E402
import pg_common as pgb  # noqa: E402
import price_semantics as ps  # noqa: E402
import reference_engine  # noqa: E402
import rent_proxy as rp  # noqa: E402
import scraper  # noqa: E402
import segments  # noqa: E402
import v3_pipeline  # noqa: E402
import verification  # noqa: E402
from test_v31_remediation import (  # noqa: E402
    CONFIG, NOW_ISO, evaluate, iso, rent_item, sale_card, sale_row,
)


def detail_page(
    listing_id=1, *, status="ACT", price=600000, floor_area=900,
    area_text=None, bedrooms=3, property_name="Test Project",
    region="Selangor", listing_type="SALE", omit=frozenset(),
    price_pretty=None,
):
    listing = {"listingId": listing_id, "localizedTitle": property_name or "Unit"}
    if status is not None:
        listing["statusCode"] = status
    if "price" not in omit:
        price_dict = {"value": price}
        if price_pretty is not None:
            price_dict["pretty"] = price_pretty
        listing["price"] = price_dict
        listing["pricePretty"] = price_pretty or f"RM {price:,.0f}"
    if "bedrooms" not in omit:
        listing["bedrooms"] = bedrooms
        listing["bathrooms"] = 2
    if "area" not in omit:
        listing["floorArea"] = floor_area
    if "project" not in omit:
        listing["propertyName"] = property_name
    if "type" not in omit:
        listing["listingType"] = listing_type
    if "region" not in omit:
        listing["regionText"] = region
        listing["additionalData"] = {"districtText": "Test", "regionText": region}
    features = []
    if "area" not in omit:
        features.append({
            "text": area_text if area_text is not None else f"{floor_area:,} sqft",
            "dataAutomationId": "listing-card-v2-area",
        })
    if "bedrooms" not in omit:
        features.append({
            "text": str(bedrooms),
            "dataAutomationId": "listing-card-v2-bedrooms",
        })
    features.append({
        "text": "Condominium", "dataAutomationId": "listing-card-v2-unit-type",
    })
    listing["listingFeatures"] = features
    listing["url"] = f"https://www.propertyguru.com.my/property-listing/test-{listing_id}"
    listing["agent"] = {"name": "Agent One", "license": "REN1"}
    data = {
        "listingData": listing,
        "descriptionBlockData": {
            "title": "About", "subtitle": "", "description": "Whole unit for sale",
        },
        "detailsData": {"metatable": {"items": []}},
        "propertyOverviewData": {},
        "amenitiesData": {"data": []},
        "facilitiesData": {"data": []},
    }
    payload = {"props": {"pageProps": {"pageData": {"data": data}}}}
    return (
        '<html><head><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(payload)
        + "</script></head><body></body></html>"
    )


def detail_for(row, **kwargs):
    listing_id = row["listing_id"]
    return verification.extract_listing_detail(
        detail_page(listing_id=listing_id, **kwargs),
        url=f"https://www.propertyguru.com.my/property-listing/test-{listing_id}",
        final_url=f"https://www.propertyguru.com.my/property-listing/test-{listing_id}",
        listing_id=listing_id, fetched_at=NOW_ISO,
    )


def apply_detail(row, **kwargs):
    detail = detail_for(row, **kwargs)
    verification.apply_detail_results([row], {str(row["listing_id"]): detail})
    return detail


def empty_search_page():
    page_data = {
        "data": {
            "listingsData": [],
            "paginationData": {"totalPages": 0, "currentPage": 1},
        },
        "resultCount": 0,
    }
    payload = {"props": {"pageProps": {"pageData": page_data}}}
    return (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(payload) + "</script></html>"
    )


class DetailEvidenceTests(unittest.TestCase):
    def test_01_active_page_missing_all_mandatory_fields_cannot_qualify(self):
        row = sale_row(1)
        detail = apply_detail(
            row, omit={"price", "area", "bedrooms", "region", "project"},
        )
        self.assertEqual(detail["status"], "active")
        self.assertFalse(row["detail_fields_matched"])
        self.assertEqual(row["evidence_level"], "LIVE_PAGE_ONLY")
        self.assertIn("price", row["detail_missing_fields"])
        self.assertIn("geographic_identity", row["detail_missing_fields"])
        self.assertFalse(row["detail_field_states"]["detail_status"]["state"]
                         == "MISMATCHED")

    def test_02_missing_price_alone_prevents_matched(self):
        row = sale_row(1)
        apply_detail(row, omit={"price"})
        self.assertFalse(row["detail_fields_matched"])
        self.assertIn("price", row["detail_missing_fields"])
        self.assertIn("whole_unit_price_semantics", row["detail_missing_fields"])

    def test_03_missing_transaction_type_prevents_matched(self):
        row = sale_row(1)
        apply_detail(row, omit={"type"})
        self.assertFalse(row["detail_fields_matched"])
        self.assertIn("transaction_type", row["detail_missing_fields"])

    def test_04_wrong_geographic_identity_is_detected(self):
        row = sale_row(1)
        apply_detail(row, region="Kuala Lumpur")
        self.assertFalse(row["detail_fields_matched"])
        self.assertEqual(
            row["detail_field_states"]["geographic_identity"]["state"],
            "MISMATCHED",
        )
        self.assertIn("geographic_identity", row["detail_mismatch_fields"])

    def test_05_structured_detail_price_and_area_are_parsed(self):
        area = round(100 * pgb.SQFT_PER_SQM, 2)
        row = sale_row(1, area_sqft=area)
        detail = verification.extract_listing_detail(
            detail_page(
                floor_area=900, area_text="900 sqft",
                price=600000, price_pretty="RM600k",
            ),
            url="https://www.propertyguru.com.my/property-listing/test-1",
            final_url="https://www.propertyguru.com.my/property-listing/test-1",
            listing_id=1, fetched_at=NOW_ISO,
        )
        self.assertEqual(detail["price_details"]["price"], 600000.0)
        self.assertEqual(detail["currency"], "MYR")
        self.assertEqual(detail["floor_area_sqft"], 900.0)
        self.assertEqual(detail["floor_area_unit_status"], "sqft")
        self.assertEqual(detail["bedrooms"], 3)
        # Square metres are converted only with an explicit unit.
        sqm = verification.extract_listing_detail(
            detail_page(floor_area=100, area_text="100 sq m"),
            url="https://www.propertyguru.com.my/property-listing/test-1",
            final_url="https://www.propertyguru.com.my/property-listing/test-1",
            listing_id=1, fetched_at=NOW_ISO,
        )
        self.assertEqual(sqm["floor_area_unit_status"], "sqm_converted")
        self.assertAlmostEqual(sqm["floor_area_sqft"], 1076.39, places=2)
        verification.apply_detail_results([row], {"1": sqm})
        self.assertTrue(row["detail_fields_matched"])

    def test_06_missing_status_does_not_imply_active(self):
        row = sale_row(1)
        detail = apply_detail(row, status=None)
        self.assertEqual(detail["status"], "status_unknown")
        self.assertEqual(detail["outcome"], "STATUS_UNKNOWN")
        self.assertFalse(row["detail_fields_matched"])
        self.assertEqual(row["verification_freshness_status"], "NOT_CHECKED")
        self.assertNotEqual(row["evidence_level"], "DETAIL_FIELDS_MATCHED")

    def test_07_cached_incomplete_evidence_cannot_gain_stronger_level(self):
        row = sale_row(1, detail_fields_matched=True,
                       evidence_level="DETAIL_FIELDS_MATCHED")
        detail = detail_for(row, omit={"price", "area"})
        verification.apply_detail_results([row], {"1": detail})
        self.assertFalse(row["detail_fields_matched"])
        self.assertNotEqual(row["evidence_level"], "DETAIL_FIELDS_MATCHED")
        self.assertEqual(evidence.evidence_level(row), "LIVE_PAGE_ONLY")
        # A second restore/evaluation cannot promote it either.
        verification.apply_detail_results([row], {"1": detail})
        self.assertEqual(evidence.evidence_level(row), "LIVE_PAGE_ONLY")


class IndependentPriceReferenceTests(unittest.TestCase):
    def _external(self, prefix=100):
        rows = []
        for offset, project in enumerate(("Ref B", "Ref C", "Ref D")):
            for idx in range(1, 5):
                rows.append(sale_row(
                    prefix + offset * 10 + idx, price=600000,
                    project_name=project,
                ))
        return rows

    def test_08_cheap_cluster_without_independent_reference_unqualified(self):
        rows = [
            sale_row(i, price=123000, area_sqft=1200,
                     project_name="Cheap Cluster")
            for i in range(1, 7)
        ]
        evaluate(rows)
        self.assertFalse(rows[0]["investment_data_eligible"])
        self.assertIn(
            rows[0]["price_reference_status"],
            {"INSUFFICIENT", "CONTRADICTORY"},
        )
        self.assertEqual(rows[0]["_hard_flags"], [])

    def test_09_genuine_discount_with_sufficient_corroboration_eligible(self):
        rows = [sale_row(1, price=300000)]
        rows += [sale_row(i, price=600000) for i in range(2, 7)]
        rows += self._external()
        # Independent low-price observations in other projects.
        for offset, project in enumerate(("Low Market A", "Low Market B",
                                          "Low Market C")):
            rows.append(sale_row(
                300 + offset, price=300000, project_name=project,
            ))
        evaluate(rows)
        self.assertEqual(rows[0]["price_reference_status"], "SUPPORTED")
        self.assertTrue(rows[0]["investment_data_eligible"])
        self.assertEqual(rows[0]["_hard_flags"], [])

    def test_10_price_changed_and_unresolved_identity_not_in_references(self):
        rows = [sale_row(i) for i in range(1, 7)]
        rows.append(sale_row(100, verification_freshness_status="PRICE_CHANGED"))
        rows.append(sale_row(101, project_identity_status="UNRESOLVED"))
        # Do not let a previous computed qualifying state linger.
        evaluate(rows)
        subject = rows[0]
        comp_ids = {
            part for part in str(subject.get("comp_listing_ids") or "").split(";")
            if part
        }
        self.assertNotIn("100", comp_ids)
        self.assertNotIn("101", comp_ids)
        self.assertFalse(reference_engine._reference_candidate_ok(
            rows[6], CONFIG, datetime(2026, 12, 16, tzinfo=timezone.utc),
        ))
        self.assertFalse(reference_engine._reference_candidate_ok(
            rows[7], CONFIG, datetime(2026, 12, 16, tzinfo=timezone.utc),
        ))

    def test_11_external_benchmark_traceback_matches_population(self):
        cheap = [
            sale_row(i, price=123000, area_sqft=1200,
                     project_name="Cheap Cluster")
            for i in range(1, 6)
        ]
        rows = cheap + self._external()
        evaluate(rows)
        subject = rows[0]
        self.assertTrue(subject["cluster_review"])
        self.assertEqual(subject["reference_basis"], "NEARBY_PROJECT_ASKING")
        comp_units = {
            part for part in str(subject.get("comp_unit_ids") or "").split(";")
            if part
        }
        self.assertTrue(comp_units)
        self.assertTrue(all(unit not in {f"unit-{i}" for i in range(1, 6)}
                            for unit in comp_units))
        self.assertEqual(subject["comparable_count"], 12)
        self.assertEqual(subject["external_comparable_count"], 12)

    def test_12_transaction_reference_not_overwritten_by_asking(self):
        subject = sale_row(1, price=600000, project_name="Ref Project")
        asking = [
            sale_row(i, price=500000, project_name="Ref Project")
            for i in range(2, 7)
        ]
        transactions = [
            sale_row(100 + i, price=650000, project_name="Ref Project",
                     reference_source_type="transaction")
            for i in range(3)
        ]
        rows = [subject] + asking
        reference_engine.build_reference_evidence(
            rows, CONFIG, now=datetime(2026, 12, 16, tzinfo=timezone.utc),
            reference_rows=rows + transactions,
        )
        ref = subject["reference_evidence"]
        self.assertEqual(ref["reference_basis"], "SAME_PROJECT_TRANSACTION")
        self.assertEqual(ref["reference_evidence_kind"], "transaction")
        self.assertEqual(ref["transaction_comparable_count"], 3)
        self.assertTrue(ref["reference_conflict"])
        self.assertTrue(
            all(unit.startswith("unit-10") for unit in ref["comp_unit_ids"]),
            ref["comp_unit_ids"],
        )


class SemanticEdgeCaseTests(unittest.TestCase):
    def test_13_monthly_suffix_malformed_and_foreign_currency(self):
        self.assertEqual(ps.parse_numeric_amount("RM2,000/month")[0], 2000.0)
        self.assertEqual(ps.parse_numeric_amount("RM350k")[0], 350000.0)
        self.assertEqual(ps.parse_numeric_amount("RM1.2 million")[0], 1_200_000.0)
        self.assertEqual(ps.parse_numeric_amount("RM35,00")[1], "malformed_numeric")
        self.assertIsNone(ps.parse_numeric_amount("RM35,00")[0])
        details = pgb.parse_price_details(
            {"listingData": {
                "id": 1, "localizedTitle": "For sale",
                "typeCode": "SALE",
                "price": {"value": 350000, "pretty": "SGD350,000"},
            }},
            listing_purpose="sale", config=CONFIG,
        )
        self.assertEqual(details["currency"], "SGD")
        self.assertEqual(details["price_semantic_status"], "UNRESOLVED")
        monthly = pgb.parse_price_details(
            {"listingData": {
                "id": 1, "localizedTitle": "RM2,000 monthly",
                "typeCode": "SALE", "price": {"value": 2000},
            }},
            listing_purpose="sale", config=CONFIG,
        )
        self.assertEqual(monthly["price"], 2000.0)
        self.assertEqual(monthly["payment_frequency"], "monthly")

    def test_14_unknown_rental_semantics_not_confirmed_by_default(self):
        entry = {"listingData": {
            "id": 1, "localizedTitle": "Ken Bangsar",
            "price": {"value": 2000, "pretty": "RM 2,000"},
        }}
        details = pgb.parse_price_details(
            entry, listing_purpose="rent", config=CONFIG,
        )
        self.assertEqual(details["price_semantic_status"], "UNRESOLVED")
        self.assertIn("rent_price_frequency_not_explicit",
                      details["price_parser_reasons"])
        self.assertNotEqual(details["rental_term_status"], "long_term")
        long_term = pgb.parse_price_details(
            {"listingData": {
                "id": 1, "typeCode": "RENT",
                "localizedTitle": "RM2,000 monthly, minimum 12 months",
                "price": {"value": 2000, "pretty": "RM 2,000 / month"},
            }},
            listing_purpose="rent", config=CONFIG,
        )
        self.assertEqual(long_term["price_semantic_status"], "SUPPORTED")
        self.assertEqual(long_term["rental_term_status"], "long_term")
        self.assertEqual(long_term["payment_frequency"], "monthly")

    def test_15_rental_specific_discrepancy_thresholds(self):
        conflict = pgb.parse_price_details(
            {"listingData": {
                "id": 1, "typeCode": "RENT",
                "localizedTitle": "Apartment monthly",
                "price": {"value": 2500, "pretty": "RM 2,000 / month"},
            }},
            listing_purpose="rent", config=CONFIG,
        )
        self.assertEqual(conflict["price_semantic_status"], "UNRESOLVED")
        tolerated = pgb.parse_price_details(
            {"listingData": {
                "id": 1, "typeCode": "RENT",
                "localizedTitle": "Apartment monthly",
                "price": {"value": 2000, "pretty": "RM 2,100 / month"},
            }},
            listing_purpose="rent", config=CONFIG,
        )
        self.assertEqual(tolerated["price_semantic_status"], "SUPPORTED")

    def test_16_decimal_size_band_boundaries_and_validation(self):
        self.assertEqual(segments.size_band(499.5, CONFIG), "0-500")
        self.assertEqual(segments.size_band(500, CONFIG), "500-750")
        self.assertEqual(segments.size_band(749.5, CONFIG), "500-750")
        self.assertEqual(segments.size_band(750, CONFIG), "750-1000")
        self.assertEqual(segments.size_band(999.9, CONFIG), "750-1000")
        self.assertEqual(segments.size_band(1000, CONFIG), "1000-1300")
        self.assertEqual(segments.size_band(float("nan"), CONFIG), "unknown")
        with self.assertRaises(ValueError):
            segments.validate_size_bands([(0, 500), (600, 1000)])
        with self.assertRaises(ValueError):
            segments.validate_size_bands([(0, 500), (400, 1000)])
        definition = segments.segment_definition(
            {"bedrooms": 2.5, "area_sqft": 900}, CONFIG,
        )
        self.assertFalse(definition["valid"])


class VerificationBudgetTests(unittest.TestCase):
    def test_17_zero_budget_causes_zero_network_calls(self):
        config = copy.deepcopy(CONFIG)
        config["verification"]["detail"]["max_total_checks"] = 0
        config["shortlist"]["max_verification_checks"] = 0
        rows = [sale_row(i) for i in range(1, 6)]

        class NoNetwork:
            calls = 0
            def get(self, *args, **kwargs):
                self.calls += 1
                raise AssertionError("zero budget must not call network")

        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "history.db")
            history.create_history_schema(db)
            scraper_obj = NoNetwork()
            stats = {}
            found = verification.fetch_details(
                rows, [1, 2, 3], scraper_obj, config, db, stats=stats,
            )
            self.assertEqual(found, {})
            self.assertEqual(scraper_obj.calls, 0)
            self.assertEqual(stats["network_requests"], 0)
        self.assertEqual(
            verification.select_detail_candidates(rows, config, max_total=0), [],
        )

    def test_18_retries_and_extra_ids_respect_budget(self):
        config = copy.deepcopy(CONFIG)
        config["verification"]["detail"]["max_total_checks"] = 3
        config["verification"]["detail"]["max_retries"] = 2
        rows = [sale_row(i) for i in range(1, 6)]
        for row in rows:
            row["adjusted_score"] = 50
        selected = verification.select_detail_candidates(
            rows, config, extra_ids=[901, 902, 903, 904], max_total=2,
        )
        self.assertLessEqual(len(selected), 2)

        class Failing:
            calls = 0
            def get(self, *args, **kwargs):
                self.calls += 1
                class Response:
                    status_code = 500
                    text = "server error"
                    url = args[0] if args else ""
                return Response()

        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "history.db")
            history.create_history_schema(db)
            failing = Failing()
            stats = {}
            verification.fetch_details(
                rows, [1, 2, 3, 4, 5], failing, config, db,
                stats=stats, max_requests=3,
            )
            self.assertLessEqual(failing.calls, 3)
            self.assertEqual(stats["network_requests"], failing.calls)
            self.assertTrue(stats["budget_exhausted"])


class PilotIsolationTests(unittest.TestCase):
    def test_19_pilot_never_touches_production_or_unrelated_projects(self):
        fake_result = {
            "scored": [], "unscored": [], "shortlist": [],
            "project_rows": [], "segment_rows": [], "project_history_rows": [],
            "verification_audit_rows": [], "suspicious_rows": [],
            "data_integrity_rows": [], "market_reference_rows": [],
            "rental_match_audit_rows": [], "opportunity_watchlist_rows": [],
            "detail_counts": {}, "detail_request_stats": {},
            "accepted_price_corrections": 0, "run_id": "r",
            "snapshot_date": "2026-12-16", "evidence_coverage": "PILOT_ONLY",
            "qualifying_history_observation": False,
            "configuration_hash": "hash", "default_shortlist_eligible": 0,
            "project_ranked": 0, "project_provisional": 0, "segment_ranked": 0,
        }
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_db = str(base / "pilot_state.db")
            rent_db = str(base / "pilot_rent.db")
            history_db = str(base / "pilot_history.db")
            output_dir = str(base / "out")
            scraper.create_state_schema(state_db)
            conn = sqlite3.connect(state_db)
            try:
                conn.execute(
                    "INSERT INTO sale_listings "
                    "(listing_id, project_name, price, area_sqft, state, area_name, "
                    "scraped_at, canonical_project_id) "
                    "VALUES (1, 'Pilot Only Project', 500000, 900, 'Selangor', "
                    "'Test', ?, 'selangor::pilot-only-project')",
                    (NOW_ISO,),
                )
                conn.commit()
            finally:
                conn.close()
            calls = {"sale": [], "rent": [], "v3": []}

            class FakeScraper:
                headers = {}
                def get(self, *args, **kwargs):
                    raise AssertionError("pilot test should not fetch")

            def fake_sale(*args, **kwargs):
                calls["sale"].append((args, kwargs))
                return 0

            def fake_rent(projects, config, scraper_obj, **kwargs):
                calls["rent"].append((projects, kwargs))
                return {}

            def fake_v3(*args, **kwargs):
                calls["v3"].append(kwargs)
                return fake_result

            with mock.patch.object(scraper, "load_config", return_value=CONFIG), \
                mock.patch.object(
                    scraper.cloudscraper, "create_scraper",
                    return_value=FakeScraper()) as create_scraper, \
                mock.patch.object(
                    scraper.dd, "discover_all_districts",
                    side_effect=AssertionError("pilot must skip global discovery"),
                ), \
                mock.patch.object(scraper, "scrape_sale_area", side_effect=fake_sale), \
                mock.patch.object(scraper, "scrape_rent_for_projects", side_effect=fake_rent), \
                mock.patch.object(scraper, "collect_unique_projects",
                                  return_value=[
                                      {"project_name": "Pilot Only Project",
                                       "state": "Selangor",
                                       "canonical_project_id": "selangor::pilot-only-project",
                                       "sale_listing_count": 1}
                                  ]) as collect_projects, \
                mock.patch.object(scraper, "calculate_all_metrics", return_value=([], [])), \
                mock.patch.object(scraper.v3_pipeline, "process_v3", side_effect=fake_v3), \
                mock.patch.object(scraper, "write_csv", return_value=None), \
                mock.patch.object(scraper.excel_export, "export_workbook", return_value=False), \
                mock.patch.object(scraper, "write_rent_listings_csv", return_value=0), \
                mock.patch.object(scraper, "write_area_progress_csv", return_value=None), \
                mock.patch.object(scraper, "write_run_metadata", return_value=None), \
                mock.patch.object(scraper, "print_summary", return_value=None):
                scraper.run_scraper(
                    pilot=True, max_areas=3, request_budget=25,
                    state_db=state_db, rent_db=rent_db,
                    history_db=history_db, output_dir=output_dir,
                )
            self.assertGreaterEqual(create_scraper.call_count, 1)
            # Global discovery was never called and only three pilot areas
            # were attempted.
            self.assertEqual(len(calls["sale"]), 3)
            for args, kwargs in calls["sale"]:
                self.assertEqual(str(args[5]), state_db)
                self.assertTrue(kwargs.get("collection_generation"))
            self.assertEqual(collect_projects.call_args.args[0], state_db)
            self.assertEqual(len(calls["rent"]), 1)
            projects, rent_kwargs = calls["rent"][0]
            self.assertEqual(len(projects), 1)
            self.assertEqual(projects[0]["project_name"], "Pilot Only Project")
            self.assertEqual(rent_kwargs["state_db"], state_db)
            self.assertEqual(rent_kwargs["rent_db"], rent_db)
            self.assertEqual(calls["v3"][0]["state_db"], state_db)
            self.assertEqual(calls["v3"][0]["rent_db"], rent_db)
            self.assertEqual(calls["v3"][0]["history_db"], history_db)
            self.assertEqual(calls["v3"][0]["mode"], "PILOT")

    def test_19b_contradictory_cli_combinations_rejected(self):
        with self.assertRaises(ValueError):
            scraper.run_scraper(rescore_only=True, refresh_rent=True)
        with self.assertRaises(ValueError):
            scraper.run_scraper(rescore_only=True, scrape_reference=True)
        with self.assertRaises(ValueError):
            scraper.run_scraper(dry_run=True, refresh_rent=True)


class ResumeAndHistoryTests(unittest.TestCase):
    def test_20_changed_search_parameters_invalidate_completed_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "state.db")
            scraper.create_state_schema(db)
            old_hash = scraper._search_param_hash(
                scraper.build_sale_url(None, "Test Area", 1, CONFIG)
            )
            scraper.upsert_scrape_state(
                db, "Selangor", "Test Area", "sale", True, 3, 3,
                coverage_status="COMPLETE", search_param_hash=old_hash,
                collection_generation="gen-1", parser_version="3.0.0",
                schema_version=scraper.SCRAPE_SCHEMA_VERSION,
            )
            state = scraper.get_scrape_state(db, "Selangor", "Test Area", "sale")
            self.assertFalse(scraper.resume_state_compatible(
                state, "different-hash", purpose="acquisition",
            ))
            self.assertFalse(scraper.resume_state_compatible(
                state, old_hash, purpose="acquisition",
            ))

            class FakeResponse:
                status_code = 200
                text = empty_search_page()
                url = "https://www.propertyguru.com.my/property-for-sale"

            class FakeScraper:
                def __init__(self):
                    self.urls = []
                def get(self, url, timeout=30):
                    self.urls.append(url)
                    return FakeResponse()

            fake = FakeScraper()
            scraper.scrape_sale_area(
                "Selangor", "Test Area", None, CONFIG, fake, db,
                resume=True, collection_generation="gen-1",
                generation_started_at=NOW_ISO,
            )
            self.assertTrue(fake.urls)
            self.assertIn("page=1", fake.urls[0])

    def test_21_interrupted_resume_does_not_purge_earlier_generation_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "state.db")
            scraper.create_state_schema(db)
            conn = sqlite3.connect(db)
            try:
                conn.execute(
                    "INSERT INTO sale_listings "
                    "(listing_id, project_name, price, area_sqft, state, area_name, "
                    "scraped_at) VALUES (1, 'Old', 500000, 900, 'Selangor', "
                    "'Test Area', '2026-01-01T00:00:00Z')"
                )
                conn.execute(
                    "INSERT INTO sale_listings "
                    "(listing_id, project_name, price, area_sqft, state, area_name, "
                    "scraped_at) VALUES (2, 'New', 500000, 900, 'Selangor', "
                    "'Test Area', '2026-12-16T12:00:00Z')"
                )
                conn.commit()
            finally:
                conn.close()
            generation = scraper.new_collection_generation("test", "acquisition")
            started = scraper.register_collection_generation(
                db, generation, "test", "acquisition",
            )
            started_again = scraper.register_collection_generation(
                db, generation, "test", "acquisition",
            )
            self.assertEqual(started, started_again)
            conn = sqlite3.connect(db)
            try:
                conn.execute(
                    "UPDATE collection_generations SET started_at = ? "
                    "WHERE generation_id = ?",
                    ("2026-12-16T00:00:00Z", generation),
                )
                conn.commit()
                started = conn.execute(
                    "SELECT started_at FROM collection_generations "
                    "WHERE generation_id = ?", (generation,),
                ).fetchone()[0]
            finally:
                conn.close()
            purged = scraper.purge_stale_area_listings(
                db, "Selangor", "Test Area", started,
            )
            self.assertEqual(purged, 1)
            conn = sqlite3.connect(db)
            try:
                ids = {row[0] for row in conn.execute(
                    "SELECT listing_id FROM sale_listings"
                )}
            finally:
                conn.close()
            self.assertEqual(ids, {2})

    def test_22_rent_only_and_partial_cannot_establish_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_db = str(base / "state.db")
            rent_db = str(base / "rent.db")
            history_db = str(base / "history.db")
            scraper.create_state_schema(state_db)
            rp.create_rent_cache_schema(rent_db)
            scraper.upsert_scrape_state(
                state_db, "Selangor", "Test", "sale", True, 1, 1,
                coverage_status="COMPLETE", search_param_hash="hash",
                collection_generation="gen", parser_version=scraper.PARSER_VERSION,
                schema_version=scraper.SCRAPE_SCHEMA_VERSION,
            )
            for index, mode in enumerate(("RENT_ONLY", "PARTIAL_REFRESH")):
                rows = [sale_row(i) for i in range(1, 7)]
                result = v3_pipeline.process_v3(
                    rows, [], CONFIG, state_db=state_db, rent_db=rent_db,
                    history_db=history_db, scraper=None, rescore_only=False,
                    run_id=f"run-{index}", snapshot_date="2026-12-16",
                    started_at=NOW_ISO, mode=mode,
                )
                self.assertFalse(result["qualifying_history_observation"], mode)
            conn = sqlite3.connect(history_db)
            conn.row_factory = sqlite3.Row
            try:
                runs = [dict(row) for row in conn.execute("SELECT * FROM runs")]
            finally:
                conn.close()
            self.assertEqual(len(runs), 2)
            self.assertTrue(all(r["qualifying_history_observation"] == 0
                                for r in runs))
            self.assertTrue(all(r["run_kind"] == "calculation_run" for r in runs))
            self.assertTrue(all(r["observation_ids_hash"] for r in runs))
            self.assertTrue(all(r["sale_source_watermark"] for r in runs))

    def test_23_future_malformed_missing_timestamps_not_fresh(self):
        future = (datetime.now(timezone.utc) + timedelta(days=2)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        self.assertIsNone(evidence.age_days(future))
        row = sale_row(1, detail_fetched_at=future,
                       verification_freshness_status="ACTIVE")
        self.assertEqual(evidence.freshness_status(row, CONFIG), "NOT_CHECKED")
        row["detail_fetched_at"] = "not-a-timestamp"
        self.assertEqual(evidence.freshness_status(row, CONFIG), "NOT_CHECKED")
        row["detail_fetched_at"] = ""
        self.assertEqual(evidence.freshness_status(row, CONFIG), "NOT_CHECKED")

    def test_24_untrusted_text_exported_as_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            path = base / "safe.xlsx"
            ok = excel_export.export_workbook(
                path,
                [("Data", [{"description": "=HYPERLINK(\"http://evil\")"}],
                  ["description"])],
            )
            self.assertTrue(ok)
            from openpyxl import load_workbook
            workbook = load_workbook(path)
            cell = workbook["Data"]["A2"]
            self.assertEqual(cell.data_type, "s")
            self.assertTrue(str(cell.value).startswith("="))
            csv_path = base / "safe.csv"
            scraper.write_csv(
                [{"description": "=1+1", "name": "+cmd"}],
                csv_path, ["description", "name"],
            )
            with open(csv_path, newline="", encoding="utf-8") as handle:
                exported = list(csv.DictReader(handle))
            self.assertEqual(exported[0]["description"], "'=1+1")
            self.assertEqual(exported[0]["name"], "'+cmd")

    def test_25_deterministic_reevaluation_and_idempotence(self):
        base = [sale_row(i) for i in range(1, 7)]
        base += [sale_row(20, price=300000)]
        first = copy.deepcopy(base)
        second = copy.deepcopy(base)
        evaluate(first)
        evaluate(second)
        fields = (
            "credibility_score", "risk_level", "credibility_eligible",
            "reference_basis", "price_reference_status",
            "investment_data_eligible", "project_rank_eligible",
            "eligibility_reasons", "_hard_flags",
        )
        self.assertEqual(
            [{f: row.get(f) for f in fields} for row in first],
            [{f: row.get(f) for f in fields} for row in second],
        )
        # Re-evaluating the same already-evaluated objects is idempotent.
        evaluate(first)
        self.assertEqual(
            [{f: row.get(f) for f in fields} for row in first],
            [{f: row.get(f) for f in fields} for row in second],
        )
        row = sale_row(1)
        detail = detail_for(row)
        states = []
        for _ in range(2):
            verification.apply_detail_results([row], {"1": detail})
            states.append(copy.deepcopy(row["detail_field_states"]))
        self.assertEqual(states[0], states[1])
        self.assertEqual(row["evidence_level"], "DETAIL_FIELDS_MATCHED")


if __name__ == "__main__":
    unittest.main()
