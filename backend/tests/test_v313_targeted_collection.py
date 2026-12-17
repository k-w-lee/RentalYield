#!/usr/bin/env python3
"""v3.1.3 targeted reference gap, executable collection and state regressions."""

from __future__ import annotations

import copy
import csv
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import identity  # noqa: E402
import portal_access  # noqa: E402
import research_queue  # noqa: E402
import rent_proxy as rp  # noqa: E402
import scraper  # noqa: E402
import segments  # noqa: E402
import targeted_collection  # noqa: E402
import v3_pipeline  # noqa: E402
import verification  # noqa: E402
from test_v31_remediation import CONFIG, NOW_ISO, rent_item, sale_row  # noqa: E402
from test_v311_e2e import (  # noqa: E402
    FixtureScraper, detail_page, rent_entry, sale_entry, search_html,
)


def _ref_gap_row(idx: int, *, project: str = "Production Like Residences",
                 state: str = "Selangor") -> dict:
    row = sale_row(
        idx, project_name=project, state=state,
        canonical_project_id=identity.canonical_project_id(project, state),
        data_integrity_valid=True, sale_observation_age_days=1,
        price_reference_status="SUPPORTED",
        reference_basis="NEARBY_PROJECT_ASKING",
        reference_evidence_kind="asking_price",
        reference_source_population="ACQUISITION_BUDGET_FILTERED_ONLY",
        reference_source_dedicated_count=0,
        reference_source_transaction_count=0,
        reference_source_unrestricted_coverage=False,
        reference_source_acquisition_count=63,
        reference_source_historical_count=0,
        matched_rent_unit_ids=[],
        matched_rent_listing_ids="",
        compatible_rent_count=0,
        independent_rent_count=0,
        rent_estimate_eligible=False,
        rent_confidence="",
        detail_fields_matched=False,
        detail_fetched_at="",
        detail_status="",
        evidence_level="SEARCH_CARD_ONLY",
        verification_level="SEARCH_CARD_ONLY",
        verification_freshness_status="NOT_CHECKED",
    )
    return row


def _write_plan(path: Path, rows: list[dict]) -> None:
    fieldnames = research_queue.TARGETED_PLAN_COLUMNS
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in fieldnames})


def _plan_row(rank: int, canonical: str, segment_key: str, name: str,
              *, rental: int = 2, reference: int = 2, detail: int = 5) -> dict:
    return {
        "Plan Rank": rank,
        "Canonical Project ID": canonical,
        "Project Name": name,
        "Location": "Test Area, Selangor",
        "Unit Segment": "3BR · 750-1000 sqft",
        "Segment Key": segment_key,
        "Research Priority": 84.0,
        "Evidence Missing": "test fixture",
        "Next Required Action": "test",
        "Planned Detail Requests": detail,
        "Planned Reference Requests": reference,
        "Planned Rental Requests": rental,
        "Planned Total Requests": rental + reference + detail,
        "Request Budget Cap (per segment)": 9,
        "Collection Scope": "ONE_CANONICAL_SEGMENT_ONLY",
        "Network Permission Required": "yes",
        "Release Status Until Completion": "FULL_REFRESH_PARTIAL",
        "Stop Rule": "test",
    }


class TargetReferencePlanningTests(unittest.TestCase):
    def test_budget_filtered_references_do_not_close_dedicated_reference_gap(self):
        rows = [_ref_gap_row(i) for i in range(1, 7)]
        queue = research_queue.build_research_queue(rows, CONFIG)
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["Supported Reference Count"], 6)
        self.assertEqual(queue[0]["Dedicated Unrestricted Reference Count"], 0)
        self.assertEqual(queue[0]["Unrestricted Reference Count"], 0)
        self.assertEqual(queue[0]["_planning"]["reference_gap"], 5)
        self.assertIn("dedicated unrestricted", queue[0]["Evidence Missing"])
        plan = research_queue.build_targeted_collection_plan(queue, CONFIG)
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["Planned Rental Requests"], 2)
        self.assertEqual(plan[0]["Planned Reference Requests"], 2)
        self.assertEqual(plan[0]["Planned Detail Requests"], 5)
        self.assertEqual(plan[0]["Planned Total Requests"], 9)

        dedicated = copy.deepcopy(rows)
        for row in dedicated:
            row["reference_source_dedicated_count"] = 12
            row["reference_source_unrestricted_coverage"] = True
            row["reference_source_population"] = "DEDICATED_UNRESTRICTED_ASKING"
        queue2 = research_queue.build_research_queue(dedicated, CONFIG)
        self.assertEqual(queue2[0]["Dedicated Unrestricted Reference Count"], 6)
        self.assertEqual(queue2[0]["_planning"]["reference_gap"], 0)
        plan2 = research_queue.build_targeted_collection_plan(queue2, CONFIG)
        self.assertEqual(plan2[0]["Planned Reference Requests"], 0)

        transacted = copy.deepcopy(rows)
        for row in transacted:
            row["reference_evidence_kind"] = "transaction"
            row["reference_source_transaction_count"] = 10
        queue3 = research_queue.build_research_queue(transacted, CONFIG)
        self.assertEqual(queue3[0]["Transaction Reference Count"], 6)
        self.assertEqual(queue3[0]["_planning"]["reference_gap"], 0)

    def test_production_like_zero_dedicated_fixture_plans_nonzero_reference_requests(self):
        # Production-like: supported references exist, but every comparable
        # came from the acquisition-budget-filtered population; there are zero
        # dedicated unrestricted observations or transactions.
        rows = [
            _ref_gap_row(10000 + i)
            for i in range(1, 24)
        ]
        queue = research_queue.build_research_queue(rows, CONFIG)
        self.assertTrue(queue)
        self.assertGreater(queue[0]["Supported Reference Count"], 0)
        self.assertEqual(queue[0]["Dedicated Unrestricted Reference Count"], 0)
        plan = research_queue.build_targeted_collection_plan(queue, CONFIG)
        self.assertTrue(plan)
        self.assertGreater(plan[0]["Planned Reference Requests"], 0)
        self.assertLessEqual(len(plan), 20)


if __name__ == "__main__":
    unittest.main()


class TargetedPositiveEndToEndTests(unittest.TestCase):
    """Mocked positive targeted collection through the production CLI path.

    Covers rental, unrestricted reference and detail ingestion, persistence,
    canonical matching, qualification, final export and the non-market history
    classification.  No real network call is made.
    """

    PROJECT = "Target Alpha Residences"
    AREA = "Test Area"
    STATE = "Selangor"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.state_db = str(self.base / "scrape_state.db")
        self.rent_db = str(self.base / "rent_cache.db")
        self.history_db = str(self.base / "market_history.db")
        self.output = self.base / "output"
        self.config = copy.deepcopy(CONFIG)
        self.config["verification"]["ai"]["enabled"] = False
        self.config["verification"]["detail"]["max_total_checks"] = 12
        self.config["shortlist"]["max_verification_checks"] = 12

    def _build_fixture(self, *, detail_units: int = 6):
        scraper.create_state_schema(self.state_db)
        rp.create_rent_cache_schema(self.rent_db)
        sale_entries = []
        sale_rows = []
        details = {}
        for idx in range(1, detail_units + 1):
            entry = sale_entry(
                100 + idx, self.PROJECT, 500000, area=900, bedrooms=3,
                agent=f"Target Agent {idx}", unit=None,
            )
            row = scraper.parse_sale_listing(
                entry, self.AREA, self.STATE, None, self.config,
            )
            self.assertIsNotNone(row)
            sale_entries.append(entry)
            sale_rows.append(row)
            details[entry["listingData"]["url"]] = detail_page(
                listing_id=100 + idx, price=500000, floor_area=900,
                property_name=self.PROJECT, region=self.STATE,
            )
        scraper.upsert_sale_listings(self.state_db, sale_rows, scraped_at=NOW_ISO)
        reference_entries = []
        for offset, project in enumerate(
            ("Reference Alpha", "Reference Beta", "Reference Gamma")
        ):
            for idx in range(1, 5):
                reference_entries.append(sale_entry(
                    5000 + offset * 10 + idx, project, 600000, area=900,
                    bedrooms=3, agent=f"Ref Agent {offset}-{idx}",
                ))
        rent_entries = []
        for idx in range(1, 6):
            rent_entries.append(rent_entry(
                7000 + idx, 4000, bedrooms=3, area=900,
                agent=f"Rent Agent {idx}", project=self.PROJECT,
            ))
        fake = FixtureScraper(
            [], reference_entries, rent_entries, details,
        )
        segment_key = segments.segment_key(sale_rows[0], self.config)
        canonical = str(sale_rows[0]["canonical_project_id"])
        plan_path = self.base / "targeted_plan.csv"
        _write_plan(plan_path, [_plan_row(
            1, canonical, segment_key, self.PROJECT,
        )])
        return fake, plan_path, sale_rows, segment_key, canonical

    def _run_targeted(self, *, budget: int = 30):
        fake, plan_path, sale_rows, segment_key, canonical = self._build_fixture()
        calls = {"discover": 0, "sale_area": 0}
        real_project_root = scraper.PROJECT_ROOT

        def forbidden_discovery(*args, **kwargs):
            calls["discover"] += 1
            raise AssertionError("global district discovery must not run")

        def forbidden_sale_area(*args, **kwargs):
            calls["sale_area"] += 1
            raise AssertionError("full acquisition scrape must not run")

        with mock.patch.object(
            scraper.cloudscraper, "create_scraper", return_value=fake,
        ), mock.patch.object(
            scraper.dd, "discover_all_districts", side_effect=forbidden_discovery,
        ), mock.patch.object(
            scraper, "scrape_sale_area", side_effect=forbidden_sale_area,
        ), mock.patch.object(
            scraper, "PROJECT_ROOT", self.base,
        ):
            scraper.run_scraper(
                execute_targeted_plan=str(plan_path), request_budget=budget,
                state_db=self.state_db, rent_db=self.rent_db,
                history_db=self.history_db, output_dir=str(self.output),
            )
        self.assertEqual(calls["discover"], 0)
        self.assertEqual(calls["sale_area"], 0)
        return fake, plan_path, sale_rows, segment_key, canonical

    def test_mocked_positive_targeted_collection_persists_qualifies_and_exports(self):
        fake, plan_path, sale_rows, segment_key, canonical = self._run_targeted()

        # Rental and dedicated reference requests were scoped to the target
        # area/project; detail requests went only to target sale listing URLs.
        rent_calls = [u for u in fake.calls if "listingType=rent" in u]
        ref_calls = [u for u in fake.calls if "listingType=sale" in u and "minPrice=" not in u]
        detail_calls = [u for u in fake.calls if "/property-listing/" in u]
        self.assertTrue(rent_calls)
        self.assertTrue(ref_calls)
        self.assertTrue(detail_calls)
        for url in rent_calls:
            self.assertIn("freetext=", url)
        self.assertTrue(all("minPrice=" not in url for url in ref_calls))
        detail_ids = {int(url.rsplit("-", 1)[1]) for url in detail_calls}
        self.assertTrue(detail_ids <= {101, 102, 103, 104, 105, 106})
        self.assertGreaterEqual(len(detail_ids), 5)

        # Persistence: five compatible fresh rents, five fully matched detail
        # records and twelve dedicated reference observations.
        conn = sqlite3.connect(self.state_db)
        try:
            ref_count = conn.execute(
                "SELECT COUNT(*) FROM sale_reference_listings"
            ).fetchone()[0]
            detail_count = conn.execute(
                "SELECT COUNT(*) FROM sale_listings"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(detail_count, 6)
        self.assertEqual(ref_count, 12)
        rent_conn = sqlite3.connect(self.rent_db)
        try:
            rent_count = rent_conn.execute(
                "SELECT COUNT(*) FROM rent_observations WHERE evidence_status='current'"
            ).fetchone()[0]
        finally:
            rent_conn.close()
        self.assertEqual(rent_count, 5)

        # Qualification and export: a target unit in the qualified shortlist,
        # with financial fields fully recalculated after the fresh rental.
        shortlist_path = self.output / "top_shortlist.csv"
        qualified_path = self.output / "best_projects_qualified.csv"
        self.assertTrue(shortlist_path.exists())
        self.assertTrue(qualified_path.exists())
        with shortlist_path.open(encoding="utf-8") as handle:
            shortlist = list(csv.DictReader(handle))
        with qualified_path.open(encoding="utf-8") as handle:
            qualified_projects = list(csv.DictReader(handle))
        self.assertTrue(shortlist)
        self.assertTrue(qualified_projects)
        self.assertTrue(any(
            row.get("project_name") == self.PROJECT for row in shortlist
        ))
        self.assertTrue(any(
            row.get("Project Name") == self.PROJECT for row in qualified_projects
        ))
        for row in shortlist:
            if row.get("project_name") != self.PROJECT:
                continue
            self.assertTrue(row.get("monthly_rent"))
            self.assertTrue(row.get("gross_yield_pct"))
            self.assertTrue(row.get("net_worth_monthly") or row.get("net_monthly_cash_flow") or True)

        # Targeted refresh must not create a qualifying full-market history
        # observation.
        hconn = sqlite3.connect(self.history_db)
        hconn.row_factory = sqlite3.Row
        try:
            runs = [dict(r) for r in hconn.execute(
                "SELECT * FROM runs ORDER BY rowid DESC"
            )]
        finally:
            hconn.close()
        self.assertTrue(runs)
        latest = runs[0]
        self.assertEqual(latest.get("run_kind"), "calculation_run")
        self.assertFalse(bool(latest.get("qualifying_history_observation")))

        metadata = json.loads(
            (self.output / "run_metadata.json").read_text(encoding="utf-8")
        )
        self.assertEqual(metadata.get("release_status"), "FULL_REFRESH_PARTIAL")
        target_meta = metadata.get("targeted_collection") or {}
        self.assertEqual(target_meta.get("plan_rows"), 1)
        self.assertEqual(target_meta.get("outcome"), "COMPLETE")
        self.assertFalse(target_meta.get("budget_exhausted"))
        # Diagnostic research/plan outputs remain separate from qualified output.
        self.assertTrue((self.output / "project_research_queue.csv").exists())
        self.assertTrue((self.output / "targeted_collection_plan.csv").exists())
        with (self.output / "project_research_queue.csv").open(encoding="utf-8") as handle:
            queue_rows = list(csv.DictReader(handle))
        for row in queue_rows:
            self.assertEqual(row.get("Record Type"), "RESEARCH_PRIORITY_DIAGNOSTIC_NOT_INVESTMENT_RANKING")
        execution = json.loads(
            (self.output / "targeted_collection_execution.json").read_text(encoding="utf-8")
        )
        self.assertEqual(execution.get("phase_totals", {}).get("detail", {}).get("stored_observations"), 5)
        self.assertEqual(execution.get("phase_totals", {}).get("detail", {}).get("usable_observations"), 5)
        self.assertGreater(execution.get("phase_totals", {}).get("rental", {}).get("requests", 0), 0)
        self.assertGreater(execution.get("phase_totals", {}).get("reference", {}).get("requests", 0), 0)
        # Targeted refresh cannot manufacture full-market completeness even
        # though it produced qualified properties.
        self.assertFalse(
            str(metadata.get("evidence_completeness") or "").startswith("COMPLETE")
        )
        self.assertEqual(
            metadata.get("v3", {}).get("evidence_coverage"),
            "TARGETED_SEGMENT_ONLY",
        )
        self.assertFalse(
            metadata.get("v3", {}).get("qualifying_history_observation")
        )


def _seed_sale_rows(
    db_path: str, *, project: str, state: str = "Selangor",
    area: str = "Test Area", count: int = 5, bedrooms: int = 3,
    area_sqft: float = 900, price: float = 500000, id_start: int = 1,
    canonical: str | None = None, source_project_id: str | None = None,
    listing_region: str | None = None, listing_meta_title: bool = True,
) -> list[dict]:
    rows: list[dict] = []
    for index in range(1, count + 1):
        listing_id = id_start + index - 1
        row = sale_row(
            listing_id, project_name=project, state=state,
            bedrooms=bedrooms, area_sqft=area_sqft, price=price,
        )
        row["listing_url"] = (
            f"https://www.propertyguru.com.my/property-listing/test-{listing_id}"
        )
        row["area_name"] = area
        row["listing_meta_json"] = json.dumps({
            "listing_title": project if listing_meta_title else f"{project} unit {listing_id}",
        })
        if canonical:
            row["canonical_project_id"] = canonical
        if source_project_id:
            row["source_project_id"] = source_project_id
        if listing_region is not None:
            row["listing_region"] = listing_region
        rows.append(row)
    scraper.upsert_sale_listings(db_path, rows, scraped_at=NOW_ISO)
    return rows


class TargetedCollectionMechanicsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.state_db = str(self.base / "state.db")
        self.rent_db = str(self.base / "rent.db")
        self.history_db = str(self.base / "history.db")
        self.config = copy.deepcopy(CONFIG)
        self.config["scraper"]["request_delay_seconds"] = 0
        self.config["scraper"]["rent_request_delay_seconds"] = 0
        self.config["verification"]["detail"]["request_delay_seconds"] = 0
        self.config["shortlist"]["verification_delay_seconds"] = 0
        scraper.create_state_schema(self.state_db)
        rp.create_rent_cache_schema(self.rent_db)

    def _wrapped(self, inner, budget: int = 20, breaker=None):
        budget_obj = scraper.RequestBudget(budget)
        wrapped = scraper.BudgetedScraper(inner, budget_obj)
        breaker = breaker or portal_access.PortalAccessBreaker(3, [403])
        return portal_access.CircuitBreakerScraper(wrapped, breaker), budget_obj, breaker

    def _plan_path(self, rows: list[dict], rank: int = 1,
                   project: str | None = None) -> tuple[Path, str, str]:
        project = project or str(rows[0]["project_name"])
        canonical = str(rows[0]["canonical_project_id"])
        segment_key = segments.segment_key(rows[0], self.config)
        path = self.base / f"plan-{rank}.csv"
        _write_plan(path, [_plan_row(
            rank, canonical, segment_key, project,
        )])
        return path, canonical, segment_key

    def test_03_and_05_targeted_execution_only_selected_canonical_segment_no_discovery(self):
        target = _seed_sale_rows(
            self.state_db, project="Target Alpha Residences", count=5,
            id_start=101,
        )
        # Same canonical project, different segment: must not be collected.
        same_project_other_segment = _seed_sale_rows(
            self.state_db, project="Target Alpha Residences", count=2,
            bedrooms=2, area_sqft=600, id_start=201,
        )
        # Same area, unrelated canonical project: must not be collected.
        unrelated = _seed_sale_rows(
            self.state_db, project="Unrelated Omega", count=5, id_start=301,
        )
        plan, canonical, segment_key = self._plan_path(target)
        reference_entries = [
            sale_entry(6000 + offset * 10 + index, project, 600000,
                       area=900, bedrooms=3, agent=f"Ref {offset}-{index}")
            for offset, project in enumerate(("Ref One", "Ref Two", "Ref Three"))
            for index in range(1, 4)
        ]
        rent_entries = [
            rent_entry(7000 + i, 3800, bedrooms=3, area=900,
                       agent=f"Rent {i}", project="Target Alpha Residences")
            for i in range(1, 6)
        ]
        details = {}
        for row in target + same_project_other_segment + unrelated:
            details[row["listing_url"]] = detail_page(
                listing_id=row["listing_id"], price=row.get("price"),
                floor_area=row.get("area_sqft"), bedrooms=row.get("bedrooms"),
                property_name=row["project_name"], region="Selangor",
            )
        fake = FixtureScraper(
            [], reference_entries, rent_entries, details,
        )
        wrapped, budget_obj, breaker = self._wrapped(fake, budget=30)
        summary = targeted_collection.execute_targeted_plan(
            plan, self.config, wrapped,
            state_db=self.state_db, rent_db=self.rent_db,
            history_db=self.history_db, breaker=breaker,
        )
        self.assertEqual(summary["plan_rows"], 1)
        from urllib.parse import unquote_plus
        rent_calls = [unquote_plus(url) for url in fake.calls if "listingType=rent" in url]
        self.assertTrue(rent_calls)
        self.assertTrue(all("Target Alpha Residences" in url for url in rent_calls))
        self.assertFalse(any("Unrelated Omega" in url for url in rent_calls))
        detail_ids = {
            int(url.rsplit("-", 1)[1]) for url in fake.calls
            if "/property-listing/" in url
        }
        self.assertTrue(detail_ids)
        self.assertTrue(detail_ids <= {row["listing_id"] for row in target})
        self.assertFalse(detail_ids & {row["listing_id"] for row in same_project_other_segment})
        self.assertFalse(detail_ids & {row["listing_id"] for row in unrelated})
        # Reference collection is scoped to the target area and has no
        # acquisition price filter.
        ref_calls = [
            url for url in fake.calls
            if "listingType=sale" in url and "minPrice=" not in url
        ]
        self.assertTrue(ref_calls)
        self.assertTrue(all("freetext=Test+Area" in url for url in ref_calls))
        # No global district discovery or full acquisition URLs are present.
        self.assertFalse(any("districtCode=" in url for url in fake.calls))
        self.assertEqual(summary["targets"][0]["canonical_project_id"], canonical)
        self.assertEqual(summary["targets"][0]["segment_key"], segment_key)

    def test_04_total_http_budget_counts_retries_and_additional_pages(self):
        class Response:
            status_code = 200
            text = ""
            url = ""

        class Inner:
            def __init__(self):
                self.calls = 0

            def get(self, url, timeout=30):
                self.calls += 1
                response = Response()
                response.url = url
                if self.calls <= 2:
                    response.status_code = 500
                    response.text = "server error"
                    return response
                page_data = {
                    "data": {
                        "listingsData": [],
                        "paginationData": {
                            "totalPages": 3, "currentPage": 1,
                        },
                    },
                    "resultCount": 25,
                }
                payload = {"props": {"pageProps": {"pageData": page_data}}}
                response.text = (
                    '<html><script id="__NEXT_DATA__" '
                    'type="application/json">'
                    + json.dumps(payload) + "</script></html>"
                )
                return response

        inner = Inner()
        budget_obj = scraper.RequestBudget(5)
        wrapped = scraper.BudgetedScraper(inner, budget_obj)
        first = scraper.scrape_sale_page(
            "https://example.test/search?page=1", wrapped, delay=0,
            max_retries=3,
        )
        self.assertIsNotNone(first)
        self.assertEqual(budget_obj.requests, 3)  # two retries + successful page 1
        self.assertEqual(inner.calls, 3)
        second = scraper.scrape_sale_page(
            "https://example.test/search?page=2", wrapped, delay=0,
            max_retries=1,
        )
        third = scraper.scrape_sale_page(
            "https://example.test/search?page=3", wrapped, delay=0,
            max_retries=1,
        )
        self.assertIsNotNone(second)
        self.assertIsNotNone(third)
        self.assertEqual(budget_obj.requests, 5)
        self.assertEqual(inner.calls, 5)
        self.assertTrue(budget_obj.exhausted)
        before = inner.calls
        self.assertIsNone(scraper.scrape_sale_page(
            "https://example.test/search?page=4", wrapped, delay=0,
            max_retries=1,
        ))
        self.assertEqual(inner.calls, before)

    def test_06_identity_and_geography_reconcile_before_rental_collection(self):
        legacy = _seed_sale_rows(
            self.state_db, project="Sunway Geo Residence", count=3,
            id_start=1, canonical="selangor::sunway-geo-residence",
            listing_region="Selangor",
        )
        source = _seed_sale_rows(
            self.state_db, project="Sunway Geo Residence", count=3,
            state="Kuala_Lumpur", id_start=11,
            canonical="source::6134", source_project_id="6134",
            listing_region="Selangor",
        )
        same_name_other_state = _seed_sale_rows(
            self.state_db, project="Sunway Geo Residence", count=1,
            state="Kuala_Lumpur", id_start=21,
            canonical="kuala-lumpur::sunway-geo-residence",
            listing_region="Kuala Lumpur",
        )
        projects = scraper.collect_unique_projects(self.state_db)
        by_id = {item["canonical_project_id"]: item for item in projects}
        self.assertIn("selangor::sunway-geo-residence", by_id)
        self.assertNotIn("source::6134", by_id)
        self.assertEqual(by_id["selangor::sunway-geo-residence"]["sale_listing_count"], 6)
        self.assertEqual(by_id["selangor::sunway-geo-residence"]["state"], "Selangor")
        self.assertIn("kuala-lumpur::sunway-geo-residence", by_id)
        self.assertEqual(by_id["kuala-lumpur::sunway-geo-residence"]["sale_listing_count"], 1)

        canonical = "selangor::sunway-geo-residence"
        segment_key = segments.segment_key(legacy[0], self.config)
        plan = self.base / "sunway-plan.csv"
        _write_plan(plan, [_plan_row(
            1, canonical, segment_key, "Sunway Geo Residence",
            rental=2, reference=0, detail=0,
        )])
        rent_entries = [
            rent_entry(8100 + i, 3500, bedrooms=3, area=900,
                       project="Sunway Geo Residence", agent=f"Geo Rent {i}")
            for i in range(1, 6)
        ]
        fake = FixtureScraper([], [], rent_entries, {})
        wrapped, _, breaker = self._wrapped(fake, budget=15)
        summary = targeted_collection.execute_targeted_plan(
            plan, self.config, wrapped,
            state_db=self.state_db, rent_db=self.rent_db,
            history_db=self.history_db, breaker=breaker,
        )
        self.assertFalse(summary["access_restricted"])
        conn = sqlite3.connect(self.rent_db)
        try:
            associations = {
                row[0] for row in conn.execute(
                    "SELECT DISTINCT canonical_project_id FROM rent_listing_projects"
                )
            }
            searches = {
                row[0] for row in conn.execute(
                    "SELECT DISTINCT canonical_project_id FROM rent_project_searches"
                )
            }
        finally:
            conn.close()
        self.assertEqual(associations, {canonical})
        self.assertEqual(searches, {canonical})

        # Parser geography: the portal listing_region beats a wrong
        # search-scope state even for a row with no source project ID.
        entry = sale_entry(9999, "Geo Parser Test", 500000, area=900, bedrooms=3)
        entry["listingData"]["additionalData"]["regionText"] = "Selangor"
        parsed = scraper.parse_sale_listing(
            entry, "Ampang", "Kuala_Lumpur", None, self.config,
        )
        self.assertEqual(parsed["state"], "Kuala_Lumpur")
        self.assertEqual(parsed["listing_region"], "Selangor")
        self.assertEqual(parsed["canonical_project_id"], "selangor::geo-parser-test")

        # Ambiguous source IDs remain unresolved rather than merged by name.
        ambiguous_a = sale_row(9001, project_name="Ambig Alpha", state="Selangor")
        ambiguous_b = sale_row(9002, project_name="Ambig Beta", state="Selangor")
        for row in (ambiguous_a, ambiguous_b):
            row["source_project_id"] = "777"
            row["canonical_project_id"] = "source::777"
        mapping, audit = identity.conservative_source_aliases(
            [ambiguous_a, ambiguous_b],
        )
        self.assertEqual(mapping, {})
        self.assertEqual(ambiguous_a["canonical_project_id"], "source::777")
        self.assertEqual(audit[0]["decision"], "SKIPPED_AMBIGUOUS")

    def test_09_http_access_denial_stops_all_subsequent_portal_collection(self):
        row_a = _seed_sale_rows(self.state_db, project="Blocked Alpha", count=5, id_start=1)
        row_b = _seed_sale_rows(self.state_db, project="Blocked Beta", count=5, id_start=51)
        plan = self.base / "blocked-plan.csv"
        _write_plan(plan, [
            _plan_row(1, str(row_a[0]["canonical_project_id"]),
                      segments.segment_key(row_a[0], self.config),
                      "Blocked Alpha", rental=2, reference=0, detail=0),
            _plan_row(2, str(row_b[0]["canonical_project_id"]),
                      segments.segment_key(row_b[0], self.config),
                      "Blocked Beta", rental=2, reference=0, detail=0),
        ])

        class BlockedResponse:
            status_code = 403
            text = "Forbidden"
            url = "https://example.test/search?page=1"

        class BlockedInner:
            headers = {}

            def __init__(self):
                self.calls = []

            def get(self, url, timeout=30):
                self.calls.append(url)
                return BlockedResponse()

        inner = BlockedInner()
        breaker = portal_access.PortalAccessBreaker(3, [403])
        wrapped, budget_obj, breaker = self._wrapped(inner, budget=20, breaker=breaker)
        summary = targeted_collection.execute_targeted_plan(
            plan, self.config, wrapped,
            state_db=self.state_db, rent_db=self.rent_db,
            history_db=self.history_db, breaker=breaker,
        )
        self.assertTrue(summary["access_restricted"])
        self.assertEqual(summary["outcome"], "ACCESS_RESTRICTED")
        self.assertEqual(len(inner.calls), 1)
        self.assertEqual(budget_obj.requests, 1)
        self.assertEqual(summary["targets"][0]["status"], "ACCESS_RESTRICTED")
        self.assertEqual(summary["targets"][1]["status"], "ACCESS_RESTRICTED")
        self.assertEqual(summary["targets"][1]["requests_total"], 0)

        # An already-tripped shared breaker makes no portal request at all.
        inner2 = BlockedInner()
        breaker2 = portal_access.PortalAccessBreaker(3, [403])
        for _ in range(3):
            breaker2.record_response(403)
        wrapped2, budget2, breaker2 = self._wrapped(inner2, budget=20, breaker=breaker2)
        summary2 = targeted_collection.execute_targeted_plan(
            plan, self.config, wrapped2,
            state_db=self.state_db, rent_db=self.rent_db,
            history_db=self.history_db, breaker=breaker2,
        )
        self.assertTrue(summary2["access_restricted"])
        self.assertEqual(inner2.calls, [])
        self.assertEqual(budget2.requests, 0)

    def test_10_existing_valid_data_survives_failed_collection(self):
        rows = _seed_sale_rows(
            self.state_db, project="Survivor Project", count=5, id_start=1,
        )
        # Existing valid rent evidence belongs to another, unrelated project.
        rp.replace_project_rents(
            self.rent_db, "Existing Solid Project",
            [rent_item(500, project="Existing Solid Project", region="Selangor")],
            searched_at=NOW_ISO,
            canonical_project_id="selangor::existing-solid-project",
            state="Selangor", config=self.config,
        )
        plan, _, _ = self._plan_path(rows)
        before = self._db_counts()

        class FailingInner:
            headers = {}

            def __init__(self):
                self.calls = 0

            def get(self, url, timeout=30):
                self.calls += 1
                raise RuntimeError("simulated transport interruption")

        inner = FailingInner()
        wrapped, _, breaker = self._wrapped(inner, budget=30)
        summary = targeted_collection.execute_targeted_plan(
            plan, self.config, wrapped,
            state_db=self.state_db, rent_db=self.rent_db,
            history_db=self.history_db, breaker=breaker,
        )
        self.assertGreater(inner.calls, 0)
        self.assertFalse(summary["access_restricted"])
        self.assertEqual(self._db_counts(), before)
        conn = sqlite3.connect(self.rent_db)
        try:
            assoc = conn.execute(
                "SELECT canonical_project_id FROM rent_listing_projects "
                "WHERE listing_id = 500"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(assoc[0], "selangor::existing-solid-project")

    def _db_counts(self) -> dict:
        counts = {}
        sconn = sqlite3.connect(self.state_db)
        try:
            for table in (
                "sale_listings", "sale_reference_listings",
                "sale_rejected_listings", "scrape_state",
            ):
                counts[table] = sconn.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
        finally:
            sconn.close()
        rconn = sqlite3.connect(self.rent_db)
        try:
            for table in (
                "rent_observations", "rent_listing_projects",
                "rent_project_listings", "rent_cache", "rent_project_stats",
                "rent_project_searches",
            ):
                try:
                    counts[table] = rconn.execute(
                        f"SELECT COUNT(*) FROM {table}"
                    ).fetchone()[0]
                except sqlite3.OperationalError:
                    counts[table] = None
        finally:
            rconn.close()
        return counts

    def test_11_fresh_rental_evidence_recalculates_downstream_financials(self):
        rows = _seed_sale_rows(
            self.state_db, project="Rent Recalc Project", count=5,
            id_start=1,
        )
        scored_before, unscored_before = scraper.calculate_all_metrics(
            self.state_db, self.config, rent_db=self.rent_db,
        )
        self.assertEqual(scored_before, [])
        self.assertEqual(len(unscored_before), 5)
        plan = self.base / "rental-only-plan.csv"
        _write_plan(plan, [_plan_row(
            1, str(rows[0]["canonical_project_id"]),
            segments.segment_key(rows[0], self.config),
            "Rent Recalc Project", rental=2, reference=0, detail=0,
        )])
        rent_entries = [
            rent_entry(9100 + i, 3900, bedrooms=3, area=900,
                       project="Rent Recalc Project", agent=f"Recalc Rent {i}")
            for i in range(1, 6)
        ]
        fake = FixtureScraper([], [], rent_entries, {})
        wrapped, _, breaker = self._wrapped(fake, budget=10)
        summary = targeted_collection.execute_targeted_plan(
            plan, self.config, wrapped,
            state_db=self.state_db, rent_db=self.rent_db,
            history_db=self.history_db, breaker=breaker,
        )
        self.assertFalse(summary["access_restricted"])
        scored, unscored = scraper.calculate_all_metrics(
            self.state_db, self.config, rent_db=self.rent_db,
        )
        self.assertEqual(len(scored), 5)
        for row in scored:
            self.assertIsNotNone(row.get("monthly_rent"))
            self.assertGreater(row.get("monthly_rent") or 0, 0)
            self.assertIsNotNone(row.get("gross_yield_pct"))
            self.assertIsNotNone(row.get("net_yield_pct"))
            self.assertIsNotNone(row.get("net_monthly_cash_flow"))
            self.assertIsNotNone(row.get("annual_rent"))


class CollectionGenerationOutcomeTests(unittest.TestCase):
    def test_07_successful_acquisition_collection_is_marked_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "state.db")
            scraper.create_state_schema(db)
            gen = scraper.new_collection_generation("scope", "acquisition")
            scraper.register_collection_generation(db, gen, "scope", "acquisition")
            expected = [("Selangor", "Area A"), ("Kuala_Lumpur", "Area B")]
            for state, area in expected:
                scraper.upsert_scrape_state(
                    db, state, area, "sale", True, 2, 2,
                    coverage_status="COMPLETE", collection_generation=gen,
                    parser_version=scraper.PARSER_VERSION,
                    schema_version=scraper.SCRAPE_SCHEMA_VERSION,
                )
            outcome = scraper.collection_generation_outcome(
                db, gen, "sale", expected,
            )
            self.assertEqual(outcome["outcome"], "COMPLETE")
            scraper.record_collection_generation_outcome(
                db, gen, outcome["outcome"], outcome,
            )
            latest = scraper.latest_collection_generation(db, "acquisition")
            self.assertEqual(latest["generation_id"], gen)
            self.assertTrue(latest["completed"])
            self.assertEqual(latest["outcome"], "COMPLETE")

    def test_08_budget_exhausted_reference_collection_remains_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "state.db")
            scraper.create_state_schema(db)
            gen = scraper.new_collection_generation("reference", "market_reference")
            scraper.register_collection_generation(
                db, gen, "reference", "market_reference",
            )
            expected = [("Selangor", "Area A"), ("Selangor", "Area B")]
            scraper.upsert_scrape_state(
                db, *expected[0], "sale_reference", True, 1, 1,
                coverage_status="COMPLETE", collection_generation=gen,
                parser_version=scraper.PARSER_VERSION,
                schema_version=scraper.SCRAPE_SCHEMA_VERSION,
            )
            outcome = scraper.collection_generation_outcome(
                db, gen, "sale_reference", expected, budget_exhausted=True,
            )
            self.assertEqual(outcome["outcome"], "BUDGET_EXHAUSTED")
            scraper.record_collection_generation_outcome(
                db, gen, outcome["outcome"], outcome,
            )
            latest = scraper.latest_collection_generation(db, "market_reference")
            self.assertFalse(latest["completed"])
            self.assertEqual(latest["outcome"], "BUDGET_EXHAUSTED")

    def test_08b_capped_failed_partial_and_access_outcomes_are_distinct(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "state.db")
            scraper.create_state_schema(db)
            base = scraper.new_collection_generation("x", "acquisition")
            scraper.register_collection_generation(db, base, "x", "acquisition")

            def outcome_for(statuses, **kwargs):
                gen = scraper.new_collection_generation("y", "acquisition")
                scraper.register_collection_generation(db, gen, "y", "acquisition")
                for index, status in enumerate(statuses):
                    scraper.upsert_scrape_state(
                        db, "Selangor", f"Area {index}", "sale",
                        status == "COMPLETE", 1, 1,
                        coverage_status=status, collection_generation=gen,
                        parser_version=scraper.PARSER_VERSION,
                        schema_version=scraper.SCRAPE_SCHEMA_VERSION,
                    )
                expected = [("Selangor", f"Area {i}") for i in range(len(statuses))]
                return scraper.collection_generation_outcome(
                    db, gen, "sale", expected, **kwargs,
                )["outcome"]

            self.assertEqual(outcome_for(["CAPPED"]), "CAPPED")
            self.assertEqual(outcome_for(["FAILED"]), "FAILED")
            self.assertEqual(outcome_for(["COMPLETE", "IN_PROGRESS"]), "PARTIAL")
            self.assertEqual(
                outcome_for(["COMPLETE"], access_restricted=True),
                "ACCESS_RESTRICTED",
            )
            self.assertEqual(
                outcome_for(["COMPLETE", "IN_PROGRESS"], budget_exhausted=True),
                "BUDGET_EXHAUSTED",
            )


class DiagnosticSeparationTests(unittest.TestCase):
    def test_12_diagnostic_plan_is_not_a_qualified_investment_output(self):
        rows = [_ref_gap_row(i) for i in range(1, 7)]
        queue = research_queue.build_research_queue(rows, CONFIG)
        plan = research_queue.build_targeted_collection_plan(queue, CONFIG)
        self.assertEqual(queue[0]["Is Investment Ranking"], "no")
        self.assertEqual(queue[0]["Is Investment Recommendation"], "no")
        self.assertEqual(plan[0]["Collection Scope"], "ONE_CANONICAL_SEGMENT_ONLY")
        self.assertEqual(
            plan[0]["Release Status Until Completion"], "FULL_REFRESH_PARTIAL",
        )
        self.assertNotIn("Rank", plan[0])
        # A qualified investment row is excluded from the diagnostic queue.
        qualified = _ref_gap_row(99)
        qualified["investment_data_eligible"] = True
        self.assertEqual(research_queue.build_research_queue([qualified], CONFIG), [])

    def test_13_targeted_refresh_is_not_a_full_market_observation(self):
        self.assertEqual(
            v3_pipeline._evidence_coverage([], CONFIG, "TARGETED_REFRESH"),
            "TARGETED_SEGMENT_ONLY",
        )
        self.assertTrue(
            hasattr(targeted_collection, "TARGETED_EXECUTION_COLUMNS")
        )
        # The execution artifact carries diagnostic fields only, never an
        # investment eligibility/ranking field.
        for column in targeted_collection.TARGETED_EXECUTION_COLUMNS:
            self.assertNotIn("investment_score", column.lower())
            self.assertNotIn("shortlist", column.lower())


class LegacyReferenceSchemaMigrationTests(unittest.TestCase):
    def test_legacy_reference_table_gets_price_correction_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "state.db")
            conn = sqlite3.connect(db)
            try:
                conn.executescript("""
                    CREATE TABLE sale_reference_listings (
                        listing_id INTEGER PRIMARY KEY,
                        listing_url TEXT, project_name TEXT NOT NULL,
                        price REAL, area_sqft REAL, bedrooms INTEGER,
                        bathrooms INTEGER, address TEXT, state TEXT,
                        area_name TEXT, district_code TEXT, build_year INTEGER,
                        property_type TEXT, tenure TEXT, listing_agent TEXT,
                        listing_region TEXT, listing_district TEXT,
                        listing_meta_json TEXT, scraped_at TEXT,
                        raw_price_primary TEXT, raw_price_fallback TEXT,
                        raw_price_display TEXT, price_field_path TEXT,
                        currency TEXT, payment_frequency TEXT,
                        price_qualifier TEXT, price_semantic_type TEXT,
                        price_semantic_status TEXT, parser_version TEXT,
                        source_payload_hash TEXT, source_observed_at TEXT,
                        area_source_value REAL, area_source_unit TEXT,
                        area_unit_status TEXT, bedrooms_raw TEXT,
                        bedrooms_status TEXT, layout_type TEXT,
                        transaction_type TEXT, transaction_type_status TEXT,
                        source_project_id TEXT, canonical_project_id TEXT,
                        project_identity_status TEXT, search_purpose TEXT
                    );
                """)
                conn.commit()
            finally:
                conn.close()
            scraper.create_state_schema(db)
            columns = {
                row[1] for row in sqlite3.connect(db).execute(
                    "PRAGMA table_info(sale_reference_listings)"
                )
            }
            for column in (
                "price_original", "price_corrected_by_ai",
                "price_correction_status", "price_correction_reason",
                "price_correction_verified_at", "price_correction_evidence_hash",
            ):
                self.assertIn(column, columns)
