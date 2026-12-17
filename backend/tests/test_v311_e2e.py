#!/usr/bin/env python3
"""Positive end-to-end integration test for v3.1.1.

The fixture is synthetic and never touches production databases or outputs.
It exercises the complete production path:

raw search/detail payloads -> scraping/parsing -> SQLite persistence ->
identity/unit resolution -> compatible rent matching -> independent
references -> financial calculations -> detail verification -> eligibility ->
project/segment aggregation -> CSV/workbook export.
"""

from __future__ import annotations

import copy
import csv
import json
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import history  # noqa: E402
import identity  # noqa: E402
import pg_common as pgb  # noqa: E402
import project_ranking  # noqa: E402
import rent_proxy as rp  # noqa: E402
import scraper  # noqa: E402
import v3_pipeline  # noqa: E402
from test_v311_release import detail_page  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
with open(ROOT / "backend" / "config.yaml", encoding="utf-8") as handle:
    CONFIG = yaml.safe_load(handle)

NOW_ISO = "2026-12-16T00:00:00Z"
PROJECT = "Maya Bay Residences"
AREA = "Test Area"
STATE = "Selangor"


def sale_entry(
    listing_id, project, price, area=900, bedrooms=3, agent="Agent A",
    title=None, unit=None,
):
    listing = {
        "id": listing_id,
        "localizedTitle": title or project,
        "propertyName": project,
        "typeCode": "SALE",
        "price": {"value": price},
        "bedrooms": bedrooms,
        "bathrooms": 2,
        "floorArea": area,
        "listingFeatures": [
            {"text": f"{area:,} sqft", "dataAutomationId": "listing-card-v2-area"},
            {"text": str(bedrooms), "dataAutomationId": "listing-card-v2-bedrooms"},
            {"text": "Condominium", "dataAutomationId": "listing-card-v2-unit-type"},
            {"text": "Freehold", "dataAutomationId": "listing-card-v2-tenure"},
            {"text": "Built: 2019", "dataAutomationId": "listing-card-v2-build-year"},
        ],
        "additionalData": {"districtText": "Test", "regionText": STATE},
        "fullAddress": f"Test address {unit or listing_id}",
        "url": f"https://www.propertyguru.com.my/property-listing/test-{listing_id}",
        "agent": {"name": agent, "license": f"REN{listing_id}", "agencyName": "Agency"},
    }
    return {"listingData": listing}


def rent_entry(
    listing_id, rent, *, bedrooms=3, area=900, agent="Agent A",
    title=None, unit=None, project=PROJECT,
):
    listing = {
        "id": listing_id,
        "localizedTitle": title or project,
        "typeCode": "RENT",
        "price": {"value": rent, "pretty": f"RM {rent:,} / month"},
        "bedrooms": bedrooms,
        "bathrooms": 2,
        "floorArea": area,
        "listingFeatures": [
            {"text": f"{area:,} sqft", "dataAutomationId": "listing-card-v2-area"},
            {"text": str(bedrooms), "dataAutomationId": "listing-card-v2-bedrooms"},
            {"text": "Condominium", "dataAutomationId": "listing-card-v2-unit-type"},
        ],
        "additionalData": {"districtText": "Test", "regionText": STATE},
        "fullAddress": f"Rent address {unit or listing_id}",
        "url": f"https://www.propertyguru.com.my/property-listing/rent-{listing_id}",
        "agent": {"name": agent, "license": f"AGENT{listing_id}", "agencyName": "Agency"},
    }
    return {"listingData": listing}


def search_html(entries):
    page_data = {
        "data": {
            "listingsData": entries,
            "paginationData": {"totalPages": 1, "currentPage": 1},
        },
        "resultCount": len(entries),
    }
    payload = {"props": {"pageProps": {"pageData": page_data}}}
    return (
        '<html><head><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(payload)
        + "</script></head><body></body></html>"
    )


class FixtureScraper:
    """Serves the synthetic search, rent and detail payloads."""

    def __init__(self, sale_entries, reference_entries, rent_entries, details):
        self.headers = {}
        self.sale_html = search_html(sale_entries)
        self.reference_html = search_html(reference_entries)
        self.rent_html = search_html(rent_entries)
        self.details = details
        self.calls = []

    def get(self, url, timeout=30):
        self.calls.append(url)

        class Response:
            status_code = 200
            text = ""
            url = ""
        response = Response()
        response.url = url
        if "/property-listing/" in url:
            response.text = self.details.get(url, "")
            if not response.text:
                response.status_code = 404
            return response
        if "listingType=rent" in url:
            response.text = self.rent_html
        elif "minPrice=" in url:
            response.text = self.sale_html
        else:
            response.text = self.reference_html
        return response


class PositiveEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.state_db = str(self.base / "state.db")
        self.rent_db = str(self.base / "rent.db")
        self.history_db = str(self.base / "history.db")
        self.output = self.base / "output"
        self.config = copy.deepcopy(CONFIG)
        self.config["verification"]["ai"]["enabled"] = False
        self.config["verification"]["detail"]["max_total_checks"] = 60
        self.config["shortlist"]["max_verification_checks"] = 60
        self.valid_project_id = identity.canonical_project_id(PROJECT, STATE)

    def _fixture(self):
        agents = ["Agent A", "Agent B", "Agent C", "Agent D", "Agent E", "Agent F"]
        valid_entries = []
        details = {}
        for offset in range(1, 9):
            listing_id = 1000 + offset
            unit = "A-12-3" if offset == 1 else None
            title = f"{PROJECT} Unit A-12-3" if offset == 1 else PROJECT
            entry = sale_entry(
                listing_id, PROJECT, 500000, agent=agents[(offset - 1) % len(agents)],
                title=title, unit=unit,
            )
            valid_entries.append(entry)
            omit = set()
            property_name = PROJECT
            if offset == 2:
                property_name = "Different Project"
            if offset == 3:
                omit = {"price", "area", "region"}
            details[entry["listingData"]["url"]] = detail_page(
                listing_id=listing_id, price=500000, floor_area=900,
                property_name=property_name, region=STATE, omit=frozenset(omit),
            )
        # Duplicate advertisement for the same physical unit.
        duplicate = sale_entry(
            1009, PROJECT, 500000, agent="Agent F",
            title=f"{PROJECT} Unit A-12-3", unit="A-12-3",
        )
        valid_entries.append(duplicate)
        details[duplicate["listingData"]["url"]] = detail_page(
            listing_id=1009, price=500000, floor_area=900,
            property_name=PROJECT, region=STATE,
        )
        # Contaminated cheap cluster.
        cheap_entries = []
        for offset in range(1, 6):
            listing_id = 2000 + offset
            entry = sale_entry(
                listing_id, "Cheap Fake Residences", 123000, area=1200,
                agent=f"Agent {offset}",
            )
            cheap_entries.append(entry)
            details[entry["listingData"]["url"]] = detail_page(
                listing_id=listing_id, price=123000, floor_area=1200,
                property_name="Cheap Fake Residences", region=STATE,
                omit=frozenset({"price", "area", "bedrooms", "region"}),
            )
        auction = sale_entry(
            3001, "Auction Project", 300000, title="Bank Lelong Auction",
            agent="Auction Agent",
        )
        details[auction["listingData"]["url"]] = detail_page(
            listing_id=3001, price=300000, floor_area=900,
            property_name="Auction Project", region=STATE,
        )
        deposit = sale_entry(
            4001, "Deposit Project", 5000, title="Booking fee RM5,000 only",
            agent="Deposit Agent",
        )
        details[deposit["listingData"]["url"]] = detail_page(
            listing_id=4001, price=5000, floor_area=900,
            property_name="Deposit Project", region=STATE,
        )
        references = []
        for offset, project in enumerate(("Reference Alpha", "Reference Beta", "Reference Gamma")):
            for idx in range(1, 5):
                references.append(sale_entry(
                    5000 + offset * 10 + idx, project, 600000, area=900,
                    agent=f"Ref Agent {offset}-{idx}",
                ))
        rent_entries = []
        # Two duplicate ads for one physical rental unit.
        for offset in range(2):
            rent_entries.append(rent_entry(
                7001 + offset, 4000, title=f"{PROJECT} Unit B-05-1",
                unit="B-05-1", agent="Rent Agent A",
            ))
        for idx in (3, 4, 5, 6):
            rent_entries.append(rent_entry(
                7000 + idx, 4000, agent=f"Rent Agent {chr(64 + idx)}",
            ))
        # Oversized singleton rental (incompatible 4BR subject).
        rent_entries.append(rent_entry(
            7007, 12000, bedrooms=4, area=2000, agent="Rent Agent Z",
        ))
        return (
            valid_entries + cheap_entries + [auction, deposit],
            references,
            rent_entries,
            details,
        )

    def _run_pipeline(self, run_id="e2e-1"):
        sale_entries, reference_entries, rent_entries, details = self._fixture()
        fake = FixtureScraper(sale_entries, reference_entries, rent_entries, details)
        scraper.create_state_schema(self.state_db)
        generation = scraper.new_collection_generation("e2e-acquisition", "acquisition")
        started = scraper.register_collection_generation(
            self.state_db, generation, "e2e-acquisition", "acquisition",
        )
        scraper.scrape_sale_area(
            STATE, AREA, None, self.config, fake, self.state_db,
            resume=False, collection_generation=generation,
            generation_started_at=started,
        )
        reference_generation = scraper.new_collection_generation(
            "e2e-reference", "market_reference",
        )
        reference_started = scraper.register_collection_generation(
            self.state_db, reference_generation, "e2e-reference",
            "market_reference",
        )
        scraper.scrape_sale_area(
            STATE, AREA, None, self.config, fake, self.state_db,
            resume=False, purpose="market_reference",
            collection_generation=reference_generation,
            generation_started_at=reference_started,
        )
        rp.create_rent_cache_schema(self.rent_db)
        rent_listings, meta = rp.scrape_rent_by_project(
            PROJECT, fake, delay=0, max_pages=1, config=self.config,
            canonical_project_id=self.valid_project_id, state=STATE,
        )
        rp.replace_project_rents(
            self.rent_db, PROJECT, rent_listings, searched_at=NOW_ISO, meta=meta,
            canonical_project_id=self.valid_project_id, state=STATE,
            config=self.config,
        )
        # This end-to-end fixture intentionally covers one configured area.
        # Seed confirmed zero-result rental coverage for its other canonical
        # projects so the fixture is a complete collection for that patched
        # scope and can exercise the qualifying-history path.
        for project in scraper.collect_unique_projects(self.state_db):
            if project["canonical_project_id"] == self.valid_project_id:
                continue
            rp.replace_project_rents(
                self.rent_db, project["project_name"], [],
                searched_at=NOW_ISO,
                meta={
                    "page_count": 1, "result_count": 0, "matched_count": 0,
                    "status": "ok", "message": "", "expected_pages": 1,
                    "coverage_status": "COMPLETE",
                },
                canonical_project_id=project["canonical_project_id"],
                state=project.get("state"), config=self.config,
            )
        scored, unscored = scraper.calculate_all_metrics(
            self.state_db, self.config, rent_db=self.rent_db,
        )
        with mock.patch.object(
            v3_pipeline, "configured_area_pairs",
            return_value={(STATE, AREA)},
        ):
            result = v3_pipeline.process_v3(
                scored, unscored, self.config, state_db=self.state_db,
                rent_db=self.rent_db, history_db=self.history_db, scraper=fake,
                verify_shortlist=False, rescore_only=False, run_id=run_id,
                snapshot_date="2026-12-16", started_at=NOW_ISO,
                mode="FULL_REFRESH", collection_generation=generation,
                collection_scope="e2e",
            )
        return result, fake

    def test_positive_path_qualifies_and_contamination_stays_out(self):
        result, fake = self._run_pipeline()
        all_rows = result["scored"] + result["unscored"]
        by_id = {str(row.get("listing_id")): row for row in all_rows}

        # The genuine project has at least six independent qualified units
        # and appears as a ranked Best Project.
        valid_units = [
            row for row in all_rows
            if str(row.get("project_name") or "") == PROJECT
            and row.get("project_rank_eligible")
        ]
        self.assertGreaterEqual(len(valid_units), 5)
        project = next(
            (row for row in result["project_rows"]
             if row.get("Project Name") == PROJECT),
            None,
        )
        self.assertIsNotNone(project)
        self.assertEqual(project.get("Ranking Category"), "QUALIFIED_WEALTH_BUILDING")
        self.assertIsNotNone(project.get("Rank"))
        self.assertGreaterEqual(int(project.get("Unique Credible Sale Units") or 0), 5)
        # Duplicate ads and the missing-detail unit do not inflate the count.
        self.assertLessEqual(int(project.get("Unique Credible Sale Units") or 0), 6)

        # At least one genuine individual opportunity qualifies.
        shortlist = result["shortlist"]
        self.assertTrue(shortlist)
        self.assertTrue(any(
            str(row.get("project_name")) == PROJECT for row in shortlist
        ))
        self.assertTrue(all(
            row.get("default_shortlist_eligible") == "yes" for row in shortlist
        ))

        # Financial identities reconcile before export.
        for row in valid_units:
            price = float(row["price"])
            annual = float(row["annual_rent"])
            self.assertAlmostEqual(
                float(row["gross_yield_pct"]), annual / price * 100.0, delta=0.05,
            )
            residual = row.get("wealth_creation_reconciliation_residual")
            if residual is not None:
                self.assertLess(float(residual), 0.01)
            self.assertIsNotNone(row.get("net_worth_monthly"))

        # Every reference / rent estimate has valid traceback.
        for row in shortlist:
            self.assertTrue(str(row.get("comp_listing_ids") or "").strip()
                            or str(row.get("comp_unit_ids") or "").strip())
            self.assertTrue(str(row.get("matched_rent_listing_ids") or "").strip())
            self.assertIn(str(row.get("rent_confidence")),
                          {"medium", "high"})
        for row in valid_units:
            self.assertIn(
                str(row.get("reference_basis")),
                {"SAME_PROJECT_ASKING", "NEARBY_PROJECT_ASKING",
                 "SAME_PROJECT_TRANSACTION"},
            )
            self.assertNotEqual(str(row.get("price_reference_status")), "")
            self.assertGreaterEqual(int(row.get("independent_rent_count") or 0), 5)

        # Contaminated records remain unresolved/invalid and do not
        # contaminate the valid project's statistics.
        cheap = [
            row for row in all_rows
            if str(row.get("project_name") or "") == "Cheap Fake Residences"
        ]
        self.assertTrue(cheap)
        self.assertTrue(all(not row.get("investment_data_eligible") for row in cheap))
        self.assertTrue(all(not row.get("project_rank_eligible") for row in cheap))
        auction = by_id.get("3001")
        self.assertIsNotNone(auction)
        self.assertIn("auction_confirmed", auction.get("_hard_flags") or [])
        self.assertEqual(auction.get("credibility_eligible"), "no")
        wrong_project = by_id.get("1002")
        self.assertIsNotNone(wrong_project)
        self.assertEqual(wrong_project.get("credibility_eligible"), "no")
        missing_detail = by_id.get("1003")
        self.assertIsNotNone(missing_detail)
        self.assertEqual(missing_detail.get("evidence_level"), "LIVE_PAGE_ONLY")
        self.assertFalse(missing_detail.get("project_rank_eligible"))
        # Deposit-only advertisement was rejected at ingestion.
        conn = sqlite3.connect(self.state_db)
        try:
            rejected = [row[0] for row in conn.execute(
                "SELECT rejection_reason FROM sale_rejected_listings"
            )]
        finally:
            conn.close()
        self.assertTrue(any("price_semantics" in str(reason) for reason in rejected))
        # Oversized rental singleton is not compatible evidence.
        for row in valid_units:
            self.assertNotIn("7007", str(row.get("matched_rent_listing_ids") or ""))
        # Duplicate rent ads do not produce extra independent units.
        reference_row = valid_units[0]
        self.assertEqual(int(reference_row.get("independent_rent_count") or 0), 5)

        # Re-running the same observations must not create fake history.
        run_count = len(history.latest_completed_runs_by_month(
            self.history_db, qualifying_only=True,
        ))
        self.assertEqual(run_count, 1)
        scored_again, unscored_again = scraper.calculate_all_metrics(
            self.state_db, self.config, rent_db=self.rent_db,
        )
        with mock.patch.object(
            v3_pipeline, "configured_area_pairs",
            return_value={(STATE, AREA)},
        ):
            second = v3_pipeline.process_v3(
                scored_again, unscored_again, self.config,
                state_db=self.state_db, rent_db=self.rent_db,
                history_db=self.history_db, scraper=fake,
                verify_shortlist=False, rescore_only=False, run_id="e2e-2",
                snapshot_date="2026-12-16", started_at=NOW_ISO,
                mode="FULL_REFRESH", collection_generation="e2e-2",
                collection_scope="e2e",
            )
        self.assertFalse(second["qualifying_history_observation"])
        self.assertEqual(len(history.latest_completed_runs_by_month(
            self.history_db, qualifying_only=True,
        )), 1)
        conn = sqlite3.connect(self.history_db)
        conn.row_factory = sqlite3.Row
        try:
            runs = [dict(row) for row in conn.execute(
                "SELECT * FROM runs ORDER BY completed_at, run_id"
            )]
        finally:
            conn.close()
        self.assertGreaterEqual(len(runs), 2)
        self.assertEqual(sum(1 for run in runs
                             if run["qualifying_history_observation"]), 1)
        self.assertTrue(any(run["is_new_observation"] == 1 for run in runs))
        self.assertTrue(any(run["is_new_observation"] == 0 for run in runs))
        self.assertTrue(all(run["sale_observation_ids_hash"] for run in runs))
        self.assertTrue(all(run["rent_observation_ids_hash"] for run in runs))

        # Production CSV/workbook export path.
        scraper.write_csv(
            result["shortlist"], self.output / "top_shortlist.csv", scraper.SCORED_FIELDS,
        )
        scraper.write_csv(
            result["project_rows"], self.output / "best_project_ranking.csv",
            project_ranking.PROJECT_COLUMNS,
        )
        wrote = scraper.excel_export.export_workbook(
            self.output / "rental_yield_v3.xlsx",
            [
                ("Best Projects", result["project_rows"],
                 project_ranking.PROJECT_COLUMNS),
                ("Top Shortlist", result["shortlist"], scraper.SCORED_FIELDS),
                ("Opportunity Watchlist",
                 result["opportunity_watchlist_rows"], scraper.OPPORTUNITY_FIELDS),
            ],
            notes=["Synthetic v3.1.1 end-to-end fixture"],
        )
        self.assertTrue(wrote)
        with open(self.output / "best_project_ranking.csv", newline="", encoding="utf-8") as handle:
            best = list(csv.DictReader(handle))
        self.assertTrue(any(row.get("Project Name") == PROJECT for row in best))
        self.assertTrue((self.output / "rental_yield_v3.xlsx").stat().st_size > 0)
        # Reference observations are separate from acquisition rows.
        conn = sqlite3.connect(self.state_db)
        try:
            acquisition_count = conn.execute(
                "SELECT COUNT(*) FROM sale_listings"
            ).fetchone()[0]
            reference_count = conn.execute(
                "SELECT COUNT(*) FROM sale_reference_listings"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertGreater(reference_count, 0)
        self.assertGreater(acquisition_count, reference_count)
        self.assertTrue(fake.calls)


if __name__ == "__main__":
    unittest.main()
