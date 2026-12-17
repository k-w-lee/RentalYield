#!/usr/bin/env python3
"""v3.1.2 evidence recovery, identity and research-queue regression tests."""

from __future__ import annotations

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
import evidence_recovery  # noqa: E402
import identity  # noqa: E402
import pg_common as pgb  # noqa: E402
import portal_access  # noqa: E402
import reference_engine  # noqa: E402
import rent_proxy as rp  # noqa: E402
import research_queue  # noqa: E402
import scraper  # noqa: E402
import v3_pipeline  # noqa: E402
import verification  # noqa: E402
from test_v31_remediation import (  # noqa: E402
    CONFIG, NOW_ISO, rent_item, sale_row,
)

NOW_DT = datetime(2026, 12, 16, tzinfo=timezone.utc)
TEMP_NOW = NOW_DT + timedelta(days=1)


def _rent_db(tmp: str) -> str:
    db = str(Path(tmp) / "rent.db")
    rp.create_rent_cache_schema(db)
    return db


def _project_rents(db: str, name: str, listings: list[dict]) -> str:
    project_id = identity.canonical_project_id(name, "Selangor")
    rp.replace_project_rents(
        db, name, listings, canonical_project_id=project_id,
        state="Selangor", searched_at=NOW_ISO, config=CONFIG,
    )
    return project_id


def _lookup(db: str, project_id: str, name: str = "Test Project"):
    lookup = rp.RentLookup(db, config=CONFIG, now=NOW_DT)
    return lookup.lookup_compatible(
        name, 3, 900, canonical_project_id=project_id,
        property_type="Condominium", layout_type="standard",
        config=CONFIG, now=NOW_DT,
    )


class EvidenceRecoveryDiagnosticsTests(unittest.TestCase):
    def test_01_unknown_whole_unit_is_not_confirmed_room_rent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _rent_db(tmp)
            listings = [rent_item(1, "Unknown Unit", whole_unit_status="unknown")]
            project_id = _project_rents(db, "Unknown Unit", listings)
            result = _lookup(db, project_id, "Unknown Unit")
            self.assertIsNone(result["monthly_rent"])
            self.assertIn("WHOLE_UNIT_STATUS_UNKNOWN", result["rent_exclusion_reason"])
            self.assertNotIn(
                "CONFIRMED_ROOM_OR_PARTIAL_RENT", result["rent_exclusion_reason"],
            )
            # A positively-observed room/partial ad is still classified as such.
            listings = [rent_item(2, "Room Unit", whole_unit_status="room_or_partial")]
            project_id = _project_rents(db, "Room Unit", listings)
            room = _lookup(db, project_id, "Room Unit")
            self.assertIn(
                "CONFIRMED_ROOM_OR_PARTIAL_RENT", room["rent_exclusion_reason"],
            )

    def test_02_legacy_fresh_timestamp_does_not_qualify_or_block_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _rent_db(tmp)
            listings = [rent_item(i, "Legacy Project") for i in range(1, 4)]
            project_id = _project_rents(db, "Legacy Project", listings)
            conn = sqlite3.connect(db)
            try:
                conn.execute(
                    "UPDATE rent_observations SET evidence_status="
                    "'legacy_v2_unverified', source_evidence='legacy_v3_migration', "
                    "whole_unit_status='unknown', rental_term_status='unknown', "
                    "rental_frequency='unknown', area_unit_status=NULL, "
                    "price_semantic_status='UNRESOLVED', parser_version=NULL, "
                    "source_payload_hash=NULL, raw_price_primary=NULL"
                )
                conn.commit()
            finally:
                conn.close()
            result = _lookup(db, project_id, "Legacy Project")
            self.assertIsNone(result["monthly_rent"])
            self.assertIn("LEGACY_RENT_PROVENANCE_MISSING", result["rent_exclusion_reason"])
            self.assertFalse(rp.is_project_rent_fresh(
                db, "Legacy Project", 30, now=NOW_DT,
                canonical_project_id=project_id, config=CONFIG,
            ))

            # The cache TTL cannot outlive the 30-day evidence-age gate.
            Path(tmp, "ttl").mkdir()
            db2 = _rent_db(str(Path(tmp) / "ttl"))
            listings = [rent_item(i, "Fresh Project") for i in range(1, 4)]
            project_id2 = _project_rents(db2, "Fresh Project", listings)
            conn = sqlite3.connect(db2)
            try:
                conn.execute(
                    "UPDATE rent_project_searches SET searched_at=?",
                    ((NOW_DT - timedelta(days=30.5)).strftime("%Y-%m-%dT%H:%M:%SZ"),),
                )
                conn.execute(
                    "UPDATE rent_observations SET observed_at=?",
                    (NOW_ISO,),
                )
                conn.commit()
            finally:
                conn.close()
            self.assertFalse(rp.is_project_rent_fresh(
                db2, "Fresh Project", 31, now=NOW_DT,
                canonical_project_id=project_id2, config=CONFIG,
            ))

    def test_03_cached_detail_reparse_preserves_observation_date(self):
        payload = {
            "listing_id": 1,
            "url": "https://www.propertyguru.com.my/property-listing/test-1",
            "final_url": "https://www.propertyguru.com.my/property-listing/test-1",
            "http_status": 200,
            "fetched_at": "2026-12-16T12:14:12Z",
            "status": "active",
            "title": "Test Project",
            "description": "Condominium for sale",
            "property_name": "Test Project",
            "price": 600000,
            "price_pretty": "RM 600,000",
            "price_type": "Asking",
            "listing_type": "SALE",
            "bedrooms": 3,
            "bedrooms_status": "unknown",
            "floor_area": 900,
            "region_text": "Selangor",
            "district_text": "Test",
            "details_json": json.dumps({
                "details": ["Condominium for sale", "900 sqft floor area"],
                "propertyOverview": {"propertyInfo": {"amenities": [
                    {"value": "900", "unit": "sqft"},
                ]}},
            }),
        }
        upgraded = verification.upgrade_legacy_cached_detail(payload)
        self.assertEqual(upgraded["fetched_at"], "2026-12-16T12:14:12Z")
        self.assertEqual(upgraded["observed_listing_id"], 1)
        self.assertEqual(upgraded["currency"], "MYR")
        self.assertEqual(upgraded["floor_area_sqft"], 900)
        self.assertEqual(upgraded["price_semantic_status"], "SUPPORTED")
        self.assertEqual(upgraded["transaction_kind"], "sale")
        row = sale_row(1, detail_fields_matched=False, evidence_level="LIVE_PAGE_ONLY")
        evaluation = verification.detail_field_evidence(row, upgraded)
        self.assertTrue(evaluation["all_mandatory_matched"], evaluation["reason"])

    def test_04_missing_rent_provenance_is_not_invented_in_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "legacy_v2.db")
            conn = sqlite3.connect(db)
            conn.executescript(
                """
                CREATE TABLE rent_project_listings (
                    listing_id INTEGER, project_name TEXT, project_title TEXT,
                    rent REAL, bedrooms INTEGER, bathrooms INTEGER,
                    area_sqft REAL, address TEXT, district TEXT, region TEXT,
                    url TEXT, source_query TEXT, scraped_at TEXT
                );
                CREATE TABLE rent_project_searches (
                    project_name TEXT PRIMARY KEY, searched_at TEXT, status TEXT,
                    page_count INTEGER, result_count INTEGER,
                    matched_count INTEGER, message TEXT
                );
                CREATE TABLE rent_project_stats (
                    project_name TEXT PRIMARY KEY, listing_count INTEGER,
                    median_rent REAL, median_rent_psf REAL, scraped_at TEXT
                );
                INSERT INTO rent_project_listings VALUES (
                    9, 'Legacy Rent', 'Legacy Rent', 2500, 3, 2, 900,
                    'Test address', 'Test', 'Selangor', 'u', 'Legacy Rent',
                    '2026-12-16T10:00:00Z'
                );
                INSERT INTO rent_project_searches VALUES (
                    'Legacy Rent', '2026-12-16T10:00:00Z', 'ok', 1, 1, 1, ''
                );
                INSERT INTO rent_project_stats VALUES (
                    'Legacy Rent', 1, 2500, 2.7778, '2026-12-16T10:00:00Z'
                );
                PRAGMA user_version = 2;
                """
            )
            conn.commit()
            conn.close()
            rp.create_rent_cache_schema(db)
            conn = sqlite3.connect(db)
            conn.row_factory = sqlite3.Row
            try:
                row = dict(conn.execute(
                    "SELECT * FROM rent_observations WHERE listing_id = 9"
                ).fetchone())
            finally:
                conn.close()
            self.assertEqual(row["evidence_status"], "legacy_v2_unverified")
            self.assertEqual(row["source_evidence"], "legacy_v2_migration")
            self.assertEqual(row["whole_unit_status"], "unknown")
            self.assertEqual(row["rental_frequency"], "unknown")
            self.assertEqual(row["rental_term_status"], "unknown")
            self.assertIsNone(row["area_unit_status"])
            self.assertIsNone(row["raw_price_primary"])
            self.assertIsNone(row["parser_version"])
            lookup = rp.RentLookup(db, config=CONFIG, now=NOW_DT)
            result = lookup.lookup_compatible(
                "Legacy Rent", 3, 900,
                canonical_project_id=identity.canonical_project_id("Legacy Rent", "Selangor"),
                property_type="Condominium", layout_type="standard", config=CONFIG,
                now=NOW_DT,
            )
            self.assertIsNone(result["monthly_rent"])
            self.assertIn("LEGACY_RENT_PROVENANCE_MISSING", result["rent_exclusion_reason"])


class ProjectIdentityTests(unittest.TestCase):
    def test_05_legacy_and_new_source_ids_remain_compatible(self):
        legacy_id = identity.canonical_project_id("Twin Towers", "Selangor")
        legacy = {
            "listing_id": 1, "project_name": "Twin Towers",
            "state": "Selangor", "canonical_project_id": legacy_id,
        }
        new = {
            "listing_id": 2, "project_name": "Twin Towers",
            "state": "Kuala_Lumpur", "listing_region": "Selangor",
            "source_project_id": "6134", "canonical_project_id": "source::6134",
        }
        mapping, audit = identity.conservative_source_aliases(
            [legacy, new], known_project_ids={legacy_id},
        )
        self.assertEqual(new["canonical_project_id"], legacy_id)
        self.assertIn("source::6134", mapping)
        self.assertEqual(audit[0]["decision"], "APPLIED")

    def test_06_wrong_location_project_identity_remains_distinct(self):
        kl = identity.canonical_project_id("Twin Towers", "Kuala_Lumpur")
        sel = identity.canonical_project_id("Twin Towers", "Selangor")
        self.assertNotEqual(kl, sel)
        rows = [
            {"listing_id": 1, "project_name": "Twin Towers", "state": "Kuala_Lumpur",
             "listing_region": "Kuala Lumpur", "source_project_id": "11",
             "canonical_project_id": "source::11"},
            {"listing_id": 2, "project_name": "Twin Towers", "state": "Selangor",
             "listing_region": "Selangor", "source_project_id": "12",
             "canonical_project_id": "source::12"},
        ]
        mapping, _ = identity.conservative_source_aliases(rows)
        self.assertNotEqual(rows[0]["canonical_project_id"], rows[1]["canonical_project_id"])
        self.assertEqual(len(mapping), 2)

    def test_10_marketing_copy_names_excluded_from_queue_but_in_identity_audit(self):
        marketing = "100% Full Loan !! 231K Studio【High ROI 14%】Ready Tenant + Cover Installment - Sepang"
        row = sale_row(1, project_name=marketing,
                       listing_title=marketing,
                       canonical_project_id="kuala-lumpur::sunway-marketing",
                       data_integrity_valid=True, sale_observation_age_days=1,
                       price_reference_status="SUPPORTED",
                       compatible_rent_count=0, independent_rent_count=0)
        self.assertTrue(pgb.is_marketing_title(marketing))
        self.assertEqual(research_queue.build_research_queue([row], CONFIG), [])
        # The identity audit still retains marketing-copy rows for review.
        with tempfile.TemporaryDirectory() as tmp:
            state_db = str(Path(tmp) / "state.db")
            scraper.create_state_schema(state_db)
            conn = sqlite3.connect(state_db)
            try:
                conn.execute(
                    "INSERT INTO sale_listings (listing_id, project_name, state, "
                    "area_name, price, area_sqft, bedrooms, scraped_at, "
                    "canonical_project_id, source_project_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (1, marketing, "Kuala_Lumpur", "Test", 500000, 900, 3,
                     "2026-12-16T00:00:00Z",
                     "kuala-lumpur::sunway-marketing", ""),
                )
                conn.commit()
            finally:
                conn.close()
            rent_db = str(Path(tmp) / "rent.db")
            rp.create_rent_cache_schema(rent_db)
            audit_rows, _ = evidence_recovery.build_identity_audit(state_db, rent_db)
            self.assertTrue(any(
                row.get("focus_project") == "MARKETING_COPY_UNRESOLVED"
                for row in audit_rows
            ))


class ReferenceSourceTests(unittest.TestCase):
    def test_13_budget_filtered_reference_population_is_labelled(self):
        acquisition = sale_row(1)
        acquisition["search_purpose"] = "acquisition"
        acquisition["sale_scraped_at"] = NOW_ISO
        self.assertEqual(
            reference_engine._reference_source_class(acquisition, CONFIG, NOW_DT),
            "acquisition_budget_filtered",
        )
        dedicated = dict(acquisition, search_purpose="market_reference",
                         _reference_only=True)
        self.assertEqual(
            reference_engine._reference_source_class(dedicated, CONFIG, NOW_DT),
            "dedicated_unrestricted_asking",
        )
        metadata = reference_engine._reference_source_metadata(
            ["1"], {"1": acquisition}, CONFIG, NOW_DT,
        )
        self.assertEqual(metadata["reference_source_population"],
                         "ACQUISITION_BUDGET_FILTERED_ONLY")
        self.assertEqual(metadata["reference_source_budget_filter_status"],
                         "ACQUISITION_BUDGET_FILTERED_ONLY")
        self.assertFalse(metadata["reference_source_unrestricted_coverage"])
        ded_meta = reference_engine._reference_source_metadata(
            ["1"], {"1": dedicated}, CONFIG, NOW_DT,
        )
        self.assertEqual(ded_meta["reference_source_population"],
                         "DEDICATED_UNRESTRICTED_ASKING")
        self.assertTrue(ded_meta["reference_source_unrestricted_coverage"])

    def test_11_no_unsupported_yield_or_return_fields_in_research_queue(self):
        row = sale_row(1)
        row["data_integrity_valid"] = True
        row["sale_observation_age_days"] = 1
        row["price_reference_status"] = "SUPPORTED"
        queue = research_queue.build_research_queue([row], CONFIG)
        self.assertTrue(queue)
        forbidden = ("yield", "return", "net_worth", "net-worth", "discount")
        for column in research_queue.QUEUE_COLUMNS:
            self.assertFalse(
                any(token in column.lower() for token in forbidden),
                column,
            )
        self.assertNotIn("Project Investment Score", queue[0])
        self.assertEqual(queue[0]["Is Investment Ranking"], "no")
        self.assertEqual(queue[0]["Is Investment Recommendation"], "no")

    def test_12_required_rent_scenario_is_not_observed_market_rent(self):
        required = research_queue.required_monthly_rent(
            600000, 900, "Condominium", CONFIG,
            target="zero_recurring_after_tax_cash_flow",
        )
        self.assertIsNotNone(required)
        self.assertGreater(required, 0)
        value = research_queue._scenario_result(
            600000, 900, "Condominium", required, CONFIG,
        )
        self.assertIsNotNone(value)
        self.assertAlmostEqual(value[0], 0.0, delta=0.5)
        row = sale_row(1)
        row["data_integrity_valid"] = True
        row["sale_observation_age_days"] = 1
        row["price_reference_status"] = "SUPPORTED"
        queue = research_queue.build_research_queue([row], CONFIG)
        self.assertTrue(queue)
        self.assertNotIn("monthly_rent", queue[0])
        self.assertNotIn("rent_confidence", queue[0])
        self.assertEqual(
            queue[0]["Required-Rent Scenario Is Not Achievable-Rent Estimate"], "yes",
        )
        self.assertIn("not an achievable-rent estimate",
                      queue[0]["Required-Rent Scenario Basis"].lower())


class CircuitBreakerTests(unittest.TestCase):
    def test_16_persistent_http_403_trips_shared_circuit_breaker(self):
        breaker = portal_access.PortalAccessBreaker(3, [403])

        class Response:
            status_code = 403

        class Inner:
            def __init__(self):
                self.calls = 0

            def get(self, *args, **kwargs):
                self.calls += 1
                return Response()

        inner = Inner()
        wrapped = portal_access.CircuitBreakerScraper(inner, breaker)
        for _ in range(2):
            self.assertEqual(wrapped.get("https://example.test/x").status_code, 403)
            self.assertFalse(breaker.tripped)
        with self.assertRaises(portal_access.PortalAccessRestricted):
            wrapped.get("https://example.test/x")
        self.assertTrue(breaker.tripped)
        self.assertEqual(inner.calls, 3)
        # No further external request is made after the breaker trips.
        with self.assertRaises(portal_access.PortalAccessRestricted):
            wrapped.get("https://example.test/y")
        self.assertEqual(inner.calls, 3)
        self.assertEqual(breaker.snapshot()["status"], "ACCESS_RESTRICTED")
        # A non-blocking response resets the consecutive counter.
        breaker2 = portal_access.PortalAccessBreaker(3, [403])
        breaker2.record_response(403)
        breaker2.record_response(200)
        breaker2.record_response(403)
        self.assertFalse(breaker2.tripped)


class OutputSeparationTests(unittest.TestCase):
    def test_09_research_queue_is_not_a_qualified_investment_output(self):
        row = sale_row(1)
        row.update({
            "data_integrity_valid": True,
            "sale_observation_age_days": 1,
            "price_reference_status": "SUPPORTED",
            "investment_data_eligible": True,
            "project_rank_eligible": True,
        })
        self.assertEqual(research_queue.build_research_queue([row], CONFIG), [])
        unqualified = sale_row(2)
        unqualified.update({
            "data_integrity_valid": True,
            "sale_observation_age_days": 1,
            "price_reference_status": "SUPPORTED",
            "investment_data_eligible": False,
            "project_rank_eligible": False,
        })
        queue = research_queue.build_research_queue([unqualified], CONFIG)
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["Record Type"],
                         "RESEARCH_PRIORITY_DIAGNOSTIC_NOT_INVESTMENT_RANKING")
        self.assertNotIn("Rank", queue[0])


class QualificationReconsiderationTests(unittest.TestCase):
    def test_07_08_17_18_recovery_and_diagnostics_through_production_path(self):
        """One healthy fixture exercises initial unscored -> recovered -> qualified.

        It also verifies: all-unqualified diagnostics exist before recovery;
        losing historical snapshot rows does not change current qualification.
        """
        from test_v311_e2e import PositiveEndToEndTests
        case = PositiveEndToEndTests("test_positive_path_qualifies_and_contamination_stays_out")
        case.setUp()
        try:
            healthy, fake = case._run_pipeline()
            self.assertTrue(healthy["shortlist"])

            # 1) Initially the rent cache has no observations: all rows unscored.
            empty_rent = str(case.base / "empty_rent.db")
            rp.create_rent_cache_schema(empty_rent)
            scored0, unscored0 = scraper.calculate_all_metrics(
                case.state_db, case.config, rent_db=empty_rent,
            )
            self.assertEqual(scored0, [])
            self.assertEqual(
                len(unscored0),
                len(healthy["scored"]) + len(healthy["unscored"]),
            )
            initial_ids = {str(row["listing_id"]) for row in unscored0}

            # 2) All-unqualified snapshot still emits usable diagnostics.
            no_qual = v3_pipeline.process_v3(
                scored0, unscored0, case.config,
                state_db=case.state_db, rent_db=empty_rent,
                history_db=case.history_db, scraper=None,
                verify_shortlist=False, rescore_only=True,
                run_id="recovery-unqualified", snapshot_date="2026-12-16",
                started_at=NOW_ISO, mode="RESCORE_ONLY",
            )
            self.assertEqual(no_qual["shortlist"], [])
            self.assertEqual(no_qual["qualified_project_rows"], [])
            self.assertTrue(no_qual["segment_rows"])
            self.assertTrue(no_qual["research_queue_rows"])
            self.assertTrue(no_qual["project_eligibility_rows"])
            self.assertGreater(len(no_qual["research_queue_rows"]), 0)
            self.assertLessEqual(len(no_qual["targeted_collection_plan_rows"]), 20)

            # 3) Genuine retained rent evidence arrives.  The old lists are
            # passed deliberately: process_v3 must recompute, not trust the
            # obsolete _is_scored flags.
            recovered = v3_pipeline.process_v3(
                scored0, unscored0, case.config,
                state_db=case.state_db, rent_db=case.rent_db,
                history_db=case.history_db, scraper=None,
                verify_shortlist=False, rescore_only=True,
                run_id="recovery-qualified", snapshot_date="2026-12-16",
                started_at=NOW_ISO, mode="RESCORE_ONLY",
            )
            self.assertTrue(recovered["shortlist"])
            self.assertTrue(recovered["qualified_project_rows"])
            self.assertTrue(any(
                str(row["listing_id"]) in initial_ids
                for row in recovered["shortlist"]
            ))
            for row in recovered["shortlist"]:
                self.assertEqual(row.get("default_shortlist_eligible"), "yes")
                self.assertIsNotNone(row.get("monthly_rent"))
                self.assertIsNotNone(row.get("net_worth_monthly"))
                self.assertIsNotNone(row.get("gross_yield_pct"))
                self.assertTrue(row.get("investment_data_eligible"))
            # After recovery no initially-unscored qualifying row is left in
            # the unscored partition.
            self.assertFalse(any(
                row.get("investment_data_eligible") for row in recovered["unscored"]
            ))

            # 4) Simulate missing historical snapshot rows (database recovery
            # gap) while keeping the actual current evidence/detail cache.
            gap_history = str(case.base / "history_gap.db")
            import shutil
            shutil.copyfile(case.history_db, gap_history)
            conn = sqlite3.connect(gap_history)
            try:
                conn.execute("DELETE FROM listing_snapshots")
                conn.execute("DELETE FROM project_snapshots")
                conn.execute("DELETE FROM segment_snapshots")
                conn.commit()
            finally:
                conn.close()
            rescore, unscored_after = scraper.calculate_all_metrics(
                case.state_db, case.config, rent_db=case.rent_db,
            )
            gap = v3_pipeline.process_v3(
                rescore, unscored_after, case.config,
                state_db=case.state_db, rent_db=case.rent_db,
                history_db=gap_history, scraper=None,
                verify_shortlist=False, rescore_only=True,
                run_id="recovery-gap-check", snapshot_date="2026-12-16",
                started_at=NOW_ISO, mode="RESCORE_ONLY",
            )
            self.assertTrue(gap["shortlist"])
            self.assertTrue(gap["qualified_project_rows"])
        finally:
            case.tearDown()


class PilotAndNetworkGuardTests(unittest.TestCase):
    def test_14_pilot_mode_never_creates_qualifying_production_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_db = str(Path(tmp) / "state.db")
            rent_db = str(Path(tmp) / "rent.db")
            history_db = str(Path(tmp) / "history.db")
            scraper.create_state_schema(state_db)
            rp.create_rent_cache_schema(rent_db)
            rows = [sale_row(i) for i in range(1, 7)]
            result = v3_pipeline.process_v3(
                rows, [], CONFIG, state_db=state_db, rent_db=rent_db,
                history_db=history_db, scraper=None, rescore_only=False,
                run_id="pilot-mode-test", snapshot_date="2026-12-16",
                started_at=NOW_ISO, mode="PILOT",
            )
            self.assertFalse(result["qualifying_history_observation"])
            conn = sqlite3.connect(history_db)
            conn.row_factory = sqlite3.Row
            try:
                runs = [dict(row) for row in conn.execute("SELECT * FROM runs")]
            finally:
                conn.close()
            self.assertTrue(runs)
            self.assertTrue(all(r["qualifying_history_observation"] == 0 for r in runs))
            self.assertTrue(all(r["run_kind"] == "calculation_run" for r in runs))

    def test_15_rescore_only_constructs_no_network_or_paid_ai_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_db = str(Path(tmp) / "state.db")
            rent_db = str(Path(tmp) / "rent.db")
            history_db = str(Path(tmp) / "history.db")
            out_dir = str(Path(tmp) / "output")
            scraper.create_state_schema(state_db)
            rp.create_rent_cache_schema(rent_db)
            scraper.upsert_scrape_state(
                state_db, "Selangor", "Test", "sale", True, 1, 1,
                coverage_status="COMPLETE", search_param_hash="hash",
                collection_generation="gen", parser_version=scraper.PARSER_VERSION,
                schema_version=scraper.SCRAPE_SCHEMA_VERSION,
            )
            with mock.patch.object(
                scraper.cloudscraper, "create_scraper",
                side_effect=AssertionError("network client created during rescore"),
            ), mock.patch.object(
                verification, "DeepSeekClient",
                side_effect=AssertionError("paid AI client created during rescore"),
            ), mock.patch.object(
                scraper.evidence_recovery, "write_recovery_artifacts",
                return_value={"summary": {}, "recovery_rows": []},
            ), mock.patch.object(
                scraper.evidence_recovery, "write_reference_source_artifacts",
                return_value={"summary": {}, "rows": []},
            ), mock.patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}):
                scraper.run_scraper(
                    rescore_only=True, state_db=state_db, rent_db=rent_db,
                    history_db=history_db, output_dir=out_dir,
                )
            self.assertTrue(Path(out_dir, "run_metadata.json").exists())


if __name__ == "__main__":
    unittest.main()
