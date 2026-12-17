#!/usr/bin/env python3
"""v3.1.4 regressions: collection completion is not evidence or profit.

The production refresh release gate must require actual terminal acquisition,
rental and dedicated-reference coverage of the full intended scope.  It must
not be satisfied by completing only the areas that happened to be started,
nor by finding a profitable/ranked project.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import identity  # noqa: E402
import rent_proxy as rp  # noqa: E402
import scraper  # noqa: E402
import v3_pipeline  # noqa: E402
from test_v311_release import empty_search_page  # noqa: E402
from test_v31_remediation import CONFIG, NOW_ISO, sale_row  # noqa: E402

STARTED = ("Selangor", "Started Area")
STOPPED = ("Selangor", "Never Started Area")


def seed_generation(
    db_path: str, *, purpose: str, listing_type: str, scope: str,
    areas: list[tuple[str, str]], coverage: str = "COMPLETE",
) -> str:
    generation = scraper.new_collection_generation(scope, purpose)
    scraper.register_collection_generation(db_path, generation, scope, purpose)
    for index, (state, area) in enumerate(areas):
        scraper.upsert_scrape_state(
            db_path, state, area, listing_type,
            coverage in {"COMPLETE", "CONFIRMED_ZERO_RESULT"}, 1, 1,
            coverage_status=coverage, search_param_hash=f"hash-{index}",
            collection_generation=generation,
            parser_version=scraper.PARSER_VERSION,
            schema_version=scraper.SCRAPE_SCHEMA_VERSION,
        )
    return generation


def seed_sale_listing(
    db_path: str, *, name: str = "Test Project", state: str = "Selangor",
    area: str = "Started Area", listing_id: int = 1,
) -> str:
    canonical = identity.canonical_project_id(name, state)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO sale_listings "
            "(listing_id, project_name, price, area_sqft, state, area_name, "
            "scraped_at, canonical_project_id) VALUES (?, ?, 500000, 900, ?, ?, ?, ?)",
            (listing_id, name, state, area, scraper.utc_now_iso(), canonical),
        )
        conn.commit()
    finally:
        conn.close()
    return canonical


def seed_fresh_zero_rent(
    db_path: str, *, name: str = "Test Project", state: str = "Selangor",
    canonical: str = "selangor::test-project",
) -> None:
    rp.replace_project_rents(
        db_path, name, [], searched_at=scraper.utc_now_iso(),
        meta={
            "page_count": 1, "result_count": 0, "matched_count": 0,
            "status": "ok", "message": "", "expected_pages": 1,
            "coverage_status": "COMPLETE",
        },
        canonical_project_id=canonical, state=state, config=CONFIG,
    )


class CollectionCompletionRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_db = str(Path(self.tmp.name) / "scrape_state.db")
        self.rent_db = str(Path(self.tmp.name) / "rent_cache.db")
        self.history_db = str(Path(self.tmp.name) / "market_history.db")
        scraper.create_state_schema(self.state_db)
        rp.create_rent_cache_schema(self.rent_db)

    def test_started_only_area_completion_is_not_full_market_coverage(self):
        with mock.patch.object(
            v3_pipeline, "configured_area_pairs",
            return_value={STARTED, STOPPED},
        ):
            seed_generation(
                self.state_db, purpose="acquisition", listing_type="sale",
                scope="max_areas=all", areas=[STARTED],
            )
            detail = v3_pipeline.collection_completion_detail(
                self.state_db, self.rent_db, CONFIG,
            )
        acquisition = detail["acquisition"]
        self.assertFalse(detail["complete"])
        self.assertFalse(acquisition["complete"])
        self.assertEqual(acquisition["expected_areas"], 2)
        self.assertEqual(acquisition["complete_areas"], 1)
        self.assertEqual(acquisition["missing_areas"], 1)

    def test_older_complete_generation_cannot_count_for_the_latest_scope(self):
        with mock.patch.object(
            v3_pipeline, "configured_area_pairs",
            return_value={STARTED, STOPPED},
        ):
            seed_generation(
                self.state_db, purpose="acquisition", listing_type="sale",
                scope="max_areas=all", areas=[STARTED, STOPPED],
            )
            # A later full-scope generation starts over but has no coverage
            # yet; the previous generation's complete rows must not leak in.
            new_generation = scraper.new_collection_generation(
                "max_areas=all", "acquisition",
            )
            scraper.register_collection_generation(
                self.state_db, new_generation, "max_areas=all", "acquisition",
            )
            detail = v3_pipeline.collection_completion_detail(
                self.state_db, self.rent_db, CONFIG,
            )
        self.assertEqual(detail["acquisition"]["generation_id"], new_generation)
        self.assertEqual(detail["acquisition"]["observed_areas"], 0)
        self.assertFalse(detail["acquisition"]["complete"])

    def test_completion_requires_acquisition_rental_and_reference_coverage(self):
        with mock.patch.object(
            v3_pipeline, "configured_area_pairs", return_value={STARTED},
        ):
            seed_generation(
                self.state_db, purpose="acquisition", listing_type="sale",
                scope="max_areas=all", areas=[STARTED],
            )
            canonical = seed_sale_listing(self.state_db)
            detail = v3_pipeline.collection_completion_detail(
                self.state_db, self.rent_db, CONFIG,
            )
            self.assertTrue(detail["acquisition"]["complete"])
            self.assertFalse(detail["rental"]["complete"])
            self.assertFalse(detail["reference"]["complete"])
            self.assertFalse(detail["complete"])

            seed_generation(
                self.state_db, purpose="market_reference",
                listing_type="sale_reference", scope="max_areas=all",
                areas=[STARTED],
            )
            detail = v3_pipeline.collection_completion_detail(
                self.state_db, self.rent_db, CONFIG,
            )
            self.assertTrue(detail["reference"]["complete"])
            self.assertFalse(detail["rental"]["complete"])
            self.assertFalse(detail["complete"])

            seed_fresh_zero_rent(
                self.rent_db, canonical=canonical,
            )
            detail = v3_pipeline.collection_completion_detail(
                self.state_db, self.rent_db, CONFIG,
            )
            self.assertTrue(detail["rental"]["complete"])
            self.assertTrue(detail["complete"])
            self.assertEqual(detail["blocking_reasons"], [])

    def test_only_started_area_cannot_establish_a_history_observation(self):
        with mock.patch.object(
            v3_pipeline, "configured_area_pairs",
            return_value={STARTED, STOPPED},
        ):
            seed_generation(
                self.state_db, purpose="acquisition", listing_type="sale",
                scope="max_areas=all", areas=[STARTED],
            )
            rows = [
                sale_row(i, matched_rent_listing_ids="r1;r2;r3")
                for i in range(1, 7)
            ]
            result = v3_pipeline.process_v3(
                rows, [], CONFIG, state_db=self.state_db, rent_db=self.rent_db,
                history_db=self.history_db, scraper=None,
                rescore_only=False, run_id="partial-scope",
                snapshot_date="2026-12-16", started_at=NOW_ISO,
                mode="FULL_REFRESH", collection_generation="partial-scope",
                collection_scope="all",
            )
        self.assertFalse(result["qualifying_history_observation"])
        acquisition = result["collection_completion"]["acquisition"]
        self.assertEqual(acquisition["complete_areas"], 1)
        self.assertEqual(acquisition["expected_areas"], 2)
        self.assertTrue(result["evidence_adequacy"]["sale_fresh"])
        self.assertTrue(result["evidence_adequacy"]["rent_fresh"])

    def test_complete_collection_history_does_not_require_profitable_rows(self):
        # With collection completion genuinely satisfied, a fresh full-market
        # observation is recorded even when no row passes the investment-data
        # gate.  Evidence adequacy and investment attractiveness are reported
        # separately and cannot block collection completion.
        rows = [
            sale_row(i, matched_rent_listing_ids="r1;r2;r3")
            for i in range(1, 7)
        ]
        with mock.patch.object(
            v3_pipeline, "collection_completion_detail",
            return_value={"complete": True},
        ):
            result = v3_pipeline.process_v3(
                rows, [], CONFIG, state_db=self.state_db, rent_db=self.rent_db,
                history_db=self.history_db, scraper=None,
                rescore_only=False, run_id="complete-scope",
                snapshot_date="2026-12-16", started_at=NOW_ISO,
                mode="FULL_REFRESH", collection_generation="complete-scope",
                collection_scope="all",
            )
        self.assertTrue(result["qualifying_history_observation"])
        self.assertEqual(
            result["evidence_adequacy"]["investment_data_eligible_rows"], 0,
        )
        self.assertEqual(result["evidence_coverage"],
                         "INSUFFICIENT_QUALIFIED_EVIDENCE")
        self.assertEqual(result["collection_completion"]["complete"], True)


class ReleaseStatusRegressionTests(unittest.TestCase):
    def test_complete_collection_releases_with_zero_ranked_projects(self):
        status = scraper.collection_release_status(
            execution_mode="FULL_REFRESH",
            collection_completion={"complete": True},
        )
        self.assertEqual(status, "FULL_REFRESH_COMPLETED")

    def test_release_remains_partial_for_incomplete_or_restricted_runs(self):
        complete = {"complete": True}
        blocked_cases = [
            {"execution_mode": "FULL_REFRESH", "collection_completion": {"complete": False}},
            {"execution_mode": "FULL_REFRESH", "collection_completion": complete,
             "access_restricted": True},
            {"execution_mode": "FULL_REFRESH", "collection_completion": complete,
             "detail_access_restricted": True},
            {"execution_mode": "FULL_REFRESH", "collection_completion": complete,
             "targeted_mode": True},
            {"execution_mode": "FULL_REFRESH", "collection_completion": complete,
             "rescore_only": True},
            {"execution_mode": "PARTIAL_REFRESH", "collection_completion": complete},
            {"execution_mode": "FULL_REFRESH"},
        ]
        for kwargs in blocked_cases:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(
                    scraper.collection_release_status(**kwargs),
                    "FULL_REFRESH_PARTIAL",
                )


class FailedPageResumeRegressionTests(unittest.TestCase):
    def test_failed_page_is_retried_not_skipped_on_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "state.db")
            scraper.create_state_schema(db)
            generation = scraper.new_collection_generation(
                "max_areas=all", "acquisition",
            )
            scraper.register_collection_generation(
                db, generation, "max_areas=all", "acquisition",
            )
            expected_hash = scraper._search_param_hash(
                scraper.build_sale_url(None, "Test Area", 1, CONFIG),
            )
            scraper.upsert_scrape_state(
                db, "Selangor", "Test Area", "sale", False, 1, 3,
                coverage_status="FAILED", search_param_hash=expected_hash,
                expected_pages=3, pages_fetched=0, parsed_count=0,
                collection_generation=generation,
                parser_version=scraper.PARSER_VERSION,
                schema_version=scraper.SCRAPE_SCHEMA_VERSION,
            )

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
                resume=True, collection_generation=generation,
                generation_started_at=NOW_ISO,
            )
            self.assertTrue(fake.urls)
            self.assertIn("page=1", fake.urls[0])
            self.assertEqual(len(fake.urls), 3)


if __name__ == "__main__":
    unittest.main()
