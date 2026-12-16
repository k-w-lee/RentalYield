import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import history  # noqa: E402


def base_row(listing_id=1, price=600_000, **overrides):
    row = {
        "listing_id": listing_id,
        "project_name": "Test Project",
        "state": "Selangor",
        "area_name": "Test",
        "price": price,
        "area_sqft": 900,
        "bedrooms": 3,
        "bathrooms": 2,
        "monthly_rent": 3000,
        "net_worth_monthly": 200,
        "net_monthly_cash_flow": 100,
        "net_yield_pct": 2.0,
        "cash_on_cash_return_pct": 5.0,
        "gross_yield_pct": 5.0,
        "credibility_score": 90,
        "adjusted_score": 50,
        "revised_investment_score": 60,
        "listing_status": "active",
        "listing_agent": "Agent A",
        "url": f"https://example.test/{listing_id}",
        "risk_level": "LOW",
        "default_shortlist_eligible": "yes",
    }
    row.update(overrides)
    return row


def project_row(project="Test Project", nw=200, rank=1, **overrides):
    row = {
        "canonical_project_id": "selangor::test-project",
        "project_name": project,
        "Location": "Test, Selangor",
        "Build Year": 2019,
        "Tenure": "Freehold",
        "Typical Purchase Price": 600000,
        "Median PSF": 666.67,
        "Median Monthly Rent": 3000,
        "Median Net Monthly Cash Flow": 100,
        "Median Net Yield (%)": 2.0,
        "Median Cash-on-Cash ROI (%)": 5.0,
        "Median Monthly Net Worth Improvement (First 5 Years)": nw,
        "25th Percentile Net Worth Improvement": nw - 10,
        "Positive Net Worth Improvement Rate (%)": 80.0,
        "Stress Cash Flow": 50,
        "Unique Credible Sale Units": 5,
        "Units Used for Medians": 5,
        "Unique Rental Comparables": 10,
        "Independent Agent Count": 3,
        "Historical Months Observed": 1,
        "Historical Consistency Score": None,
        "Suspicious Listing Rate (%)": 0,
        "Project Credibility Score": 90,
        "Project Investment Score": 70,
        "Ranking Confidence": "PROVISIONAL",
        "Best Credible Listing URL": "https://example.test/1",
        "Last Refreshed": "2026-12-16",
        "Rank": rank,
    }
    row.update(overrides)
    return row


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "history.db")
        history.create_history_schema(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_schema_and_version(self):
        conn = sqlite3.connect(self.db)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, history.SCHEMA_VERSION)
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
        finally:
            conn.close()
        for table in (
            "runs", "listing_snapshots", "project_snapshots", "listing_units",
            "unit_registry", "listing_details", "verification_cache",
        ):
            self.assertIn(table, tables)

    def test_resolve_units_uses_explicit_token_then_listing_id(self):
        rows = [
            base_row(1),
            base_row(2),
            base_row(3, unit_token="a-12-3"),
            base_row(4, unit_token="a-12-3", price=650_000),
        ]
        history.resolve_units(self.db, rows, "2026-12-16")
        self.assertNotEqual(rows[0]["canonical_unit_id"], rows[1]["canonical_unit_id"])
        self.assertEqual(rows[2]["canonical_unit_id"], rows[3]["canonical_unit_id"])
        # canonical_unit_id stability is by listing id even if a price changes.
        first = rows[0]["canonical_unit_id"]
        changed = [base_row(1, price=700_000)]
        history.resolve_units(self.db, changed, "2027-01-16")
        self.assertEqual(first, changed[0]["canonical_unit_id"])

    def test_save_run_preserves_disappeared_listings(self):
        row1 = base_row(1)
        row2 = base_row(2)
        history.resolve_units(self.db, [row1], "2026-12-16")
        history.save_run(
            self.db, run_id="run-1", snapshot_date="2026-12-16",
            rows=[row1], project_rows=[project_row()],
        )
        history.resolve_units(self.db, [row2], "2027-01-16")
        history.save_run(
            self.db, run_id="run-2", snapshot_date="2027-01-16",
            rows=[row2], project_rows=[project_row()],
        )
        conn = sqlite3.connect(self.db)
        try:
            ids = {r[0] for r in conn.execute(
                "SELECT listing_id FROM listing_snapshots"
            )}
            metrics = json.loads(conn.execute(
                "SELECT financial_metrics FROM listing_snapshots WHERE listing_id=1"
            ).fetchone()[0])
        finally:
            conn.close()
        self.assertEqual(ids, {1, 2})
        self.assertEqual(metrics["net_worth_monthly"], 200)

    def test_repeated_runs_in_same_month_are_not_extra_history(self):
        row = base_row(1)
        history.resolve_units(self.db, [row], "2026-12-16")
        history.save_run(
            self.db, run_id="run-1", snapshot_date="2026-12-16",
            rows=[row], project_rows=[project_row(nw=100, rank=2)],
        )
        history.save_run(
            self.db, run_id="run-2", snapshot_date="2026-12-16",
            rows=[row], project_rows=[project_row(nw=900, rank=1)],
        )
        # An incomplete run must not enter history.
        history.save_run(
            self.db, run_id="run-3", snapshot_date="2026-12-16",
            rows=[row], project_rows=[project_row(nw=2000, rank=1)],
            completed=False,
        )
        runs = history.latest_completed_runs_by_month(self.db)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["run_id"], "run-2")
        rows = history.project_history(self.db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["median_net_worth_5y"], 900)

    def test_project_history_selects_one_run_per_month(self):
        row = base_row(1)
        history.resolve_units(self.db, [row], "2026-11-01")
        for run_id, month, value in (
            ("run-nov", "2026-11-16", 100),
            ("run-dec-1", "2026-12-16", 200),
            ("run-dec-2", "2026-12-17", 300),
        ):
            history.save_run(
                self.db, run_id=run_id, snapshot_date=month,
                rows=[row], project_rows=[project_row(nw=value)],
            )
        rows = history.project_history(self.db)
        by_month = {r["snapshot_month"]: r for r in rows}
        self.assertEqual(set(by_month), {"2026-11", "2026-12"})
        self.assertEqual(by_month["2026-11"]["median_net_worth_5y"], 100)
        self.assertEqual(by_month["2026-12"]["median_net_worth_5y"], 300)

    def test_run_fields_include_required_snapshot_columns(self):
        row = base_row(1)
        history.resolve_units(self.db, [row], "2026-12-16")
        history.save_run(self.db, run_id="run-1", snapshot_date="2026-12-16", rows=[row])
        conn = sqlite3.connect(self.db)
        try:
            columns = [r[1] for r in conn.execute("PRAGMA table_info(listing_snapshots)")]
            values = conn.execute("SELECT * FROM listing_snapshots").fetchone()
        finally:
            conn.close()
        for field in (
            "run_id", "snapshot_date", "listing_id", "canonical_project_id",
            "canonical_unit_id", "listing_price", "estimated_rent",
            "financial_metrics", "credibility_score", "adjusted_score",
            "listing_status", "agent_identifier",
        ):
            self.assertIn(field, columns)
        self.assertEqual(values[0], "run-1")


class HistoryCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "history.db")
        history.create_history_schema(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_detail_cache_ttl_and_invalidation(self):
        detail = {
            "listing_id": 1, "title": "Test", "description": "Desc",
            "status": "active", "fetched_at": history.utc_now(),
        }
        history.upsert_detail(self.db, detail)
        self.assertIsNotNone(history.cached_detail(self.db, 1, 30))
        # Force an old fetch timestamp by writing directly.
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                "UPDATE listing_details SET fetched_at='2020-01-01T00:00:00Z' WHERE listing_id=1"
            )
            conn.commit()
        finally:
            conn.close()
        self.assertIsNone(history.cached_detail(self.db, 1, 30))

    def test_ai_cache_round_trip(self):
        history.put_ai_cache(
            self.db, "key-1", listing_id=1, provider="deepseek", model="m",
            prompt_version="v3.0", content_hash="abc",
            response={"classification": "REAL", "confidence": 0.9},
            source_urls=["https://example.test"],
        )
        cached = history.get_ai_cache(self.db, "key-1")
        self.assertEqual(cached["classification"], "REAL")
        self.assertEqual(cached["_cache"]["provider"], "deepseek")


if __name__ == "__main__":
    unittest.main()
