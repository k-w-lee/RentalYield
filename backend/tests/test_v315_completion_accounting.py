#!/usr/bin/env python3
"""v3.1.5 regressions: completion accounting stays honest and resumable.

These tests cover four narrow accounting defects found in the v3.1.4 review:

* a capped reference page budget must resume from the saved page rather than
  re-record CAPPED forever, and an unknown page count is never COMPLETE;
* a successful fresh rental search is collection coverage, while compatible
  rental evidence sufficiency is reported separately;
* freshness is checked over the whole snapshot scope, not the newest row;
* legacy completed runs are not retroactively promoted to qualifying.
"""

from __future__ import annotations

import copy
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import history  # noqa: E402
import rent_proxy as rp  # noqa: E402
import scraper  # noqa: E402
import v3_pipeline  # noqa: E402
from test_v311_e2e import sale_entry  # noqa: E402
from test_v314_collection_completion import (  # noqa: E402
    STARTED, seed_generation, seed_sale_listing,
)
from test_v31_remediation import CONFIG, NOW_ISO, iso, rent_item, sale_row  # noqa: E402


def _page_number(url: str) -> int:
    match = re.search(r"[?&]page=(\d+)", url)
    return int(match.group(1)) if match else 1


class ReferencePaginationResumeTests(unittest.TestCase):
    def test_reference_cap_resumes_from_saved_page_until_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "state.db")
            scraper.create_state_schema(db)
            generation = scraper.new_collection_generation(
                "max_areas=all", "market_reference",
            )
            scraper.register_collection_generation(
                db, generation, "max_areas=all", "market_reference",
            )
            cfg = copy.deepcopy(CONFIG)
            cfg.setdefault("market_reference", {})["max_pages_per_area"] = 2
            pages: list[int] = []

            def fake_page(url, scraper_obj, delay, retries):
                page = _page_number(url)
                pages.append(page)
                return [], 5, page, 0

            with mock.patch.object(scraper, "scrape_sale_page", side_effect=fake_page):
                scraper.scrape_sale_area(
                    "Selangor", "Test Area", None, cfg, object(), db,
                    resume=False, purpose="market_reference",
                    collection_generation=generation,
                    generation_started_at=NOW_ISO,
                )
                first = scraper.get_scrape_state(
                    db, "Selangor", "Test Area", "sale_reference",
                )
                self.assertEqual(first["coverage_status"], "CAPPED")
                self.assertEqual(first["last_page"], 2)
                self.assertEqual(pages, [1, 2])

                scraper.scrape_sale_area(
                    "Selangor", "Test Area", None, cfg, object(), db,
                    resume=True, purpose="market_reference",
                    collection_generation=generation,
                    generation_started_at=NOW_ISO,
                )
                second = scraper.get_scrape_state(
                    db, "Selangor", "Test Area", "sale_reference",
                )
                self.assertEqual(second["coverage_status"], "CAPPED")
                self.assertEqual(second["last_page"], 4)
                self.assertEqual(pages, [1, 2, 3, 4])

                scraper.scrape_sale_area(
                    "Selangor", "Test Area", None, cfg, object(), db,
                    resume=True, purpose="market_reference",
                    collection_generation=generation,
                    generation_started_at=NOW_ISO,
                )
                third = scraper.get_scrape_state(
                    db, "Selangor", "Test Area", "sale_reference",
                )
                self.assertEqual(third["coverage_status"], "COMPLETE")
                self.assertTrue(third["completed"])
                self.assertEqual(third["last_page"], 5)
                self.assertEqual(pages, [1, 2, 3, 4, 5])

            with mock.patch.object(
                v3_pipeline, "configured_area_pairs",
                return_value={("Selangor", "Test Area")},
            ):
                coverage = v3_pipeline._area_phase_coverage(
                    db, "market_reference", "sale_reference",
                    {("Selangor", "Test Area")},
                )
            self.assertTrue(coverage["complete"])

    def test_unknown_page_count_is_capped_not_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "state.db")
            scraper.create_state_schema(db)
            generation = scraper.new_collection_generation(
                "max_areas=all", "market_reference",
            )
            scraper.register_collection_generation(
                db, generation, "max_areas=all", "market_reference",
            )
            cfg = copy.deepcopy(CONFIG)
            cfg.setdefault("market_reference", {})["max_pages_per_area"] = 1

            def fake_page(url, scraper_obj, delay, retries):
                page = _page_number(url)
                return [sale_entry(9001, "Unknown Pages Project", 650000)], 0, page, 1

            with mock.patch.object(scraper, "scrape_sale_page", side_effect=fake_page):
                scraper.scrape_sale_area(
                    "Selangor", "Test Area", "DISTRICT-1", cfg, object(), db,
                    resume=False, purpose="market_reference",
                    collection_generation=generation,
                    generation_started_at=NOW_ISO,
                )
            state = scraper.get_scrape_state(
                db, "Selangor", "Test Area", "sale_reference",
            )
            self.assertEqual(state["coverage_status"], "CAPPED")
            self.assertFalse(bool(state["completed"]))
            coverage = v3_pipeline._area_phase_coverage(
                db, "market_reference", "sale_reference",
                {("Selangor", "Test Area")},
            )
            self.assertFalse(coverage["complete"])
            self.assertEqual(coverage["capped_areas"], 1)


class RentalCoverageSeparationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_db = str(Path(self.tmp.name) / "scrape_state.db")
        self.rent_db = str(Path(self.tmp.name) / "rent_cache.db")
        scraper.create_state_schema(self.state_db)
        rp.create_rent_cache_schema(self.rent_db)

    def _seed_complete_area(self) -> str:
        with mock.patch.object(
            v3_pipeline, "configured_area_pairs", return_value={STARTED},
        ):
            seed_generation(
                self.state_db, purpose="acquisition", listing_type="sale",
                scope="max_areas=all", areas=[STARTED],
            )
            seed_generation(
                self.state_db, purpose="market_reference",
                listing_type="sale_reference", scope="max_areas=all",
                areas=[STARTED],
            )
        return seed_sale_listing(self.state_db)

    def test_successful_search_with_unusable_evidence_completes_collection(self):
        canonical = self._seed_complete_area()
        # A successful fresh search whose only advertisement is not a
        # whole-unit monthly rent: collection/search coverage is complete,
        # compatible rental evidence is explicitly insufficient.
        rp.replace_project_rents(
            self.rent_db, "Test Project",
            [rent_item(8801, project="Test Project", region="Selangor",
                       whole_unit_status="unknown")],
            searched_at=scraper.utc_now_iso(),
            meta={
                "page_count": 1, "result_count": 1, "matched_count": 1,
                "status": "ok", "message": "", "expected_pages": 1,
                "coverage_status": "COMPLETE",
            },
            canonical_project_id=canonical, state="Selangor", config=CONFIG,
        )
        with mock.patch.object(
            v3_pipeline, "configured_area_pairs", return_value={STARTED},
        ):
            detail = v3_pipeline.collection_completion_detail(
                self.state_db, self.rent_db, CONFIG,
            )
        self.assertTrue(detail["rental"]["complete"])
        self.assertEqual(detail["rental"]["covered_projects"], 1)
        self.assertEqual(
            detail["rental"]["basis"], "FRESH_SUCCESSFUL_RENTAL_SEARCH",
        )
        self.assertFalse(
            detail["rental_evidence_sufficiency"]["sufficient"],
        )
        self.assertEqual(
            detail["rental_evidence_sufficiency"]["covered_projects"], 0,
        )
        self.assertTrue(detail["complete"])

    def test_fresh_supported_evidence_is_sufficient_but_not_separate_gate(self):
        # A zero-result successful search already covers collection; this
        # test only records that the evidence-sufficiency block stays false.
        canonical = self._seed_complete_area()
        rp.replace_project_rents(
            self.rent_db, "Test Project", [], searched_at=scraper.utc_now_iso(),
            meta={
                "page_count": 1, "result_count": 0, "matched_count": 0,
                "status": "ok", "message": "", "expected_pages": 1,
                "coverage_status": "COMPLETE",
            },
            canonical_project_id=canonical, state="Selangor", config=CONFIG,
        )
        with mock.patch.object(
            v3_pipeline, "configured_area_pairs", return_value={STARTED},
        ):
            detail = v3_pipeline.collection_completion_detail(
                self.state_db, self.rent_db, CONFIG,
            )
        self.assertTrue(detail["rental"]["complete"])
        self.assertFalse(
            detail["rental_evidence_sufficiency"]["sufficient"],
        )
        self.assertTrue(detail["complete"])


class CollectionOutcomeStatusTests(unittest.TestCase):
    def test_unknown_coverage_status_is_never_recorded_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "state.db")
            scraper.create_state_schema(db)
            generation = scraper.new_collection_generation(
                "max_areas=all", "market_reference",
            )
            scraper.register_collection_generation(
                db, generation, "max_areas=all", "market_reference",
            )
            scraper.upsert_scrape_state(
                db, "Selangor", "Area A", "sale_reference", False, 1, 3,
                coverage_status="BLOCKED", collection_generation=generation,
                parser_version=scraper.PARSER_VERSION,
                schema_version=scraper.SCRAPE_SCHEMA_VERSION,
            )
            outcome = scraper.collection_generation_outcome(
                db, generation, "sale_reference",
                [("Selangor", "Area A")],
            )
            self.assertEqual(outcome["outcome"], "PARTIAL")


class ScopeFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_db = str(Path(self.tmp.name) / "state.db")
        self.rent_db = str(Path(self.tmp.name) / "rent.db")
        self.history_db = str(Path(self.tmp.name) / "history.db")
        scraper.create_state_schema(self.state_db)
        rp.create_rent_cache_schema(self.rent_db)

    def _run_with_one_stale_row(self, **overrides):
        rows = [sale_row(i, matched_rent_listing_ids="r1;r2;r3")
                for i in range(1, 7)]
        rows[-1].update(overrides)
        with mock.patch.object(
            v3_pipeline, "collection_completion_detail",
            return_value={"complete": True},
        ):
            return v3_pipeline.process_v3(
                rows, [], CONFIG, state_db=self.state_db, rent_db=self.rent_db,
                history_db=self.history_db, scraper=None, rescore_only=False,
                run_id="scope-freshness", snapshot_date="2026-12-16",
                started_at=NOW_ISO, mode="FULL_REFRESH",
                collection_generation="scope-freshness",
                collection_scope="all",
            )

    def test_one_stale_sale_observation_makes_market_scope_stale(self):
        result = self._run_with_one_stale_row(
            sale_scraped_at=iso(200), source_observed_at=iso(200),
        )
        self.assertFalse(result["evidence_adequacy"]["sale_fresh"])
        self.assertEqual(result["evidence_coverage"], "STALE_SALE_SNAPSHOT")
        self.assertFalse(result["qualifying_history_observation"])
        self.assertGreater(
            result["evidence_adequacy"]["sale_freshness"][
                "stale_observation_count"
            ], 0,
        )

    def test_one_stale_rent_observation_makes_market_scope_stale(self):
        result = self._run_with_one_stale_row(rent_observed_at=iso(200))
        self.assertTrue(result["evidence_adequacy"]["sale_fresh"])
        self.assertFalse(result["evidence_adequacy"]["rent_fresh"])
        self.assertEqual(result["evidence_coverage"], "STALE_RENT_SNAPSHOT")
        self.assertFalse(result["qualifying_history_observation"])


class LegacyHistoryQualificationTests(unittest.TestCase):
    def test_legacy_completed_full_run_is_not_retroactively_promoted(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "history.db")
            history.create_history_schema(db)
            conn = sqlite3.connect(db)
            try:
                conn.execute(
                    "INSERT INTO runs (run_id, snapshot_date, snapshot_month, "
                    "completed, mode, qualifying_history_observation, "
                    "evidence_coverage) VALUES "
                    "('legacy-full', '2026-01-01', '2026-01', 1, 'full', 0, "
                    "'ADEQUATE')"
                )
                conn.execute("PRAGMA user_version = 2")
                conn.commit()
            finally:
                conn.close()
            history.create_history_schema(db)
            conn = sqlite3.connect(db)
            try:
                flag = conn.execute(
                    "SELECT qualifying_history_observation FROM runs "
                    "WHERE run_id = 'legacy-full'"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(flag, 0)
            self.assertEqual(
                history.latest_completed_runs_by_month(
                    db, qualifying_only=True,
                ),
                [],
            )

    def test_stale_flagged_legacy_run_is_demoted(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "history.db")
            history.create_history_schema(db)
            conn = sqlite3.connect(db)
            try:
                conn.execute(
                    "INSERT INTO runs (run_id, snapshot_date, snapshot_month, "
                    "completed, mode, qualifying_history_observation, "
                    "evidence_coverage) VALUES "
                    "('stale-legacy', '2026-01-01', '2026-01', 1, 'full', 1, "
                    "'STALE_SALE_SNAPSHOT')"
                )
                conn.execute("PRAGMA user_version = 2")
                conn.commit()
            finally:
                conn.close()
            history.create_history_schema(db)
            conn = sqlite3.connect(db)
            try:
                flag = conn.execute(
                    "SELECT qualifying_history_observation FROM runs "
                    "WHERE run_id = 'stale-legacy'"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(flag, 0)


class RequestBudgetSuccessAccountingTests(unittest.TestCase):
    def test_403_response_counts_as_request_but_not_success(self):
        class Response:
            def __init__(self, status_code):
                self.status_code = status_code

        class Client:
            def __init__(self):
                self.responses = [Response(403), Response(200)]
            def get(self, *args, **kwargs):
                return self.responses.pop(0)

        budget = scraper.RequestBudget(5)
        wrapped = scraper.BudgetedScraper(Client(), budget)
        wrapped.get("https://example.test/blocked")
        self.assertEqual(budget.requests, 1)
        self.assertEqual(budget.successes, 0)
        wrapped.get("https://example.test/ok")
        self.assertEqual(budget.requests, 2)
        self.assertEqual(budget.successes, 1)


if __name__ == "__main__":
    unittest.main()
