import sys
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import project_ranking  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
with open(ROOT / "backend" / "config.yaml", encoding="utf-8") as handle:
    CONFIG = yaml.safe_load(handle)


def unit_row(idx, *, nw=100, price=600_000, agent="Agent A", project_id="selangor::test",
             project="Test Project", credible="yes", risk="LOW", **overrides):
    row = {
        "listing_id": idx,
        "canonical_project_id": project_id,
        "canonical_unit_id": f"unit-{idx}",
        "project_name": project,
        "state": "Selangor",
        "area_name": "Test",
        "price": price,
        "psf": price / 900,
        "area_sqft": 900,
        "bedrooms": 3,
        "bathrooms": 2,
        "build_year": 2019,
        "tenure": "Freehold",
        "monthly_rent": 3000,
        "net_worth_monthly": nw,
        "net_monthly_cash_flow": 100,
        "stress_net_monthly_cash_flow": 50,
        "gross_yield_pct": 5.0,
        "net_yield_pct": 2.0,
        "cash_on_cash_return_pct": 5.0,
        "rental_evidence_score": 8.0,
        "rent_confidence": "high",
        "stress_resilience_score": 7.0,
        "listing_agent": agent,
        "listing_status": "active",
        "url": f"https://example.test/{idx}",
        "credibility_score": 90,
        "credibility_eligible": credible,
        "risk_level": risk,
        "requires_manual_verification": "no",
        "adjusted_score": 60,
    }
    row.update(overrides)
    return row


def project_rows(project_id="selangor::test", project="Test Project", **kwargs):
    return [
        unit_row(i, project_id=project_id, project=project, **kwargs)
        for i in range(1, 6)
    ]


def previous(month, nw, project_id="selangor::test"):
    return {
        "canonical_project_id": project_id,
        "snapshot_month": month,
        "median_net_worth_5y": nw,
    }


class ProjectRankingTests(unittest.TestCase):
    def test_medians_not_means_and_outliers_do_not_dominate(self):
        rows = [
            unit_row(1, nw=10_000, price=2_000_000),
            unit_row(2, nw=100, price=600_000),
            unit_row(3, nw=100, price=600_000),
            unit_row(4, nw=100, price=600_000),
            unit_row(5, nw=100, price=600_000),
            unit_row(6, nw=100, price=600_000),
        ]
        projects = project_ranking.build_current_project_metrics(
            rows, CONFIG, {"Test Project": 10}, "2026-12-16",
        )
        project = projects[0]
        self.assertEqual(project["Project Name"], "Test Project")
        self.assertEqual(project["Median Monthly Net Worth Improvement (First 5 Years)"], 100)
        self.assertEqual(project["Typical Purchase Price"], 600000)
        self.assertEqual(project["Unique Credible Sale Units"], 6)
        self.assertEqual(project["Unique Rental Comparables"], 10)
        self.assertEqual(project["Ranking Confidence"], "PROVISIONAL")

    def test_duplicate_unit_ads_count_once(self):
        rows = project_rows()
        duplicate = unit_row(99)
        duplicate["canonical_unit_id"] = rows[0]["canonical_unit_id"]
        rows.append(duplicate)
        projects = project_ranking.build_current_project_metrics(
            rows, CONFIG, {"Test Project": 10}, "2026-12-16",
        )
        project = projects[0]
        self.assertEqual(project["Unique Credible Sale Units"], 5)
        self.assertEqual(project["Independent Agent Count"], 1)

    def test_per_agent_cap_limits_sample_but_unique_count_stays(self):
        rows = [unit_row(i, agent="Agent A") for i in range(1, 7)]
        rows += [unit_row(7, agent="Agent B")]
        projects = project_ranking.build_current_project_metrics(
            rows, CONFIG, {"Test Project": 10}, "2026-12-16",
        )
        project = projects[0]
        self.assertEqual(project["Unique Credible Sale Units"], 7)
        self.assertEqual(project["Independent Agent Count"], 2)
        self.assertEqual(project["Units Used for Medians"], 6)

    def test_minimum_current_evidence(self):
        projects = project_ranking.build_current_project_metrics(
            project_rows()[:4], CONFIG, {"Test Project": 10}, "2026-12-16",
        )
        project = projects[0]
        self.assertFalse(project["_qualified_current"])
        projects = project_ranking.apply_history_to_projects(projects, [], CONFIG, "2026-12")
        ranked = project_ranking.rank_project_rows(projects)
        self.assertEqual(ranked[0]["Rank"], None)
        self.assertEqual(ranked[0]["Ranking Confidence"], "INSUFFICIENT_EVIDENCE")

    def test_rental_comparables_threshold(self):
        projects = project_ranking.build_current_project_metrics(
            project_rows(), CONFIG, {"Test Project": 4}, "2026-12-16",
        )
        self.assertFalse(projects[0]["_qualified_current"])

    def test_negative_net_worth_is_visible_for_positive_rate_analysis(self):
        rows = project_rows(nw=-100)
        projects = project_ranking.build_current_project_metrics(
            rows, CONFIG, {"Test Project": 10}, "2026-12-16",
        )
        self.assertTrue(projects[0]["_qualified_current"])
        projects = project_ranking.apply_history_to_projects(projects, [], CONFIG, "2026-12")
        ranked = project_ranking.rank_project_rows(projects)
        self.assertEqual(ranked[0]["Rank"], 1)
        self.assertEqual(ranked[0]["Positive Net Worth Improvement Rate (%)"], 0.0)
        self.assertEqual(ranked[0]["Ranking Confidence"], "PROVISIONAL")

    def test_low_unit_rent_confidence_is_reflected_in_rental_evidence(self):
        rows = project_rows()
        for row in rows:
            row["rent_confidence"] = "low"
            row["rental_evidence_score"] = 3.0
        projects = project_ranking.build_current_project_metrics(
            rows, CONFIG, {"Test Project": 10}, "2026-12-16",
        )
        self.assertTrue(projects[0]["_qualified_current"])
        self.assertEqual(projects[0]["Unique Credible Sale Units"], 5)
        self.assertLess(projects[0]["_rental_evidence_score"], 8.0)

    def test_provisional_then_three_month_history(self):
        projects = project_ranking.build_current_project_metrics(
            project_rows(), CONFIG, {"Test Project": 10}, "2026-12-16",
        )
        projects = project_ranking.apply_history_to_projects(projects, [], CONFIG, "2026-12")
        project = projects[0]
        self.assertEqual(project["Ranking Confidence"], "PROVISIONAL")
        self.assertIsNone(project["Historical Consistency Score"])
        self.assertEqual(project["Historical Months Observed"], 1)

        projects = project_ranking.build_current_project_metrics(
            project_rows(), CONFIG, {"Test Project": 10}, "2027-02-16",
        )
        projects = project_ranking.apply_history_to_projects(
            projects, [previous("2026-12", 100), previous("2027-01", 120)], CONFIG, "2027-02",
        )
        project = projects[0]
        self.assertEqual(project["Historical Months Observed"], 3)
        self.assertIsNotNone(project["Historical Consistency Score"])
        self.assertEqual(project["Ranking Confidence"], "HISTORICAL_MEDIUM")
        self.assertGreater(project["Project Investment Score"], 0)

    def test_six_months_is_strong_confidence(self):
        projects = project_ranking.build_current_project_metrics(
            project_rows(), CONFIG, {"Test Project": 10}, "2027-05-16",
        )
        prior = [previous(f"2026-{m:02d}", 100) for m in range(10, 13)]
        prior += [previous("2027-01", 100), previous("2027-02", 100), previous("2027-03", 100)]
        projects = project_ranking.apply_history_to_projects(projects, prior, CONFIG, "2027-05")
        self.assertEqual(projects[0]["Historical Months Observed"], 7)
        self.assertEqual(projects[0]["Ranking Confidence"], "HISTORICAL_STRONG")

    def test_project_score_uses_every_configured_component(self):
        projects = project_ranking.build_current_project_metrics(
            project_rows(), CONFIG, {"Test Project": 10}, "2026-12-16",
        )
        projects = project_ranking.apply_history_to_projects(projects, [], CONFIG, "2026-12")
        components = projects[0]["_components"]
        self.assertEqual(set(components), set(CONFIG["project_ranking"]["weights"]))

    def test_historical_consistency_formula(self):
        stable = project_ranking.historical_consistency([100, 100, 100], CONFIG)
        self.assertEqual(stable["score"], 100)
        volatile = project_ranking.historical_consistency([100, -100, 100], CONFIG)
        self.assertGreater(volatile["positive_rate"], 0)
        self.assertLess(volatile["score"], stable["score"])
        insufficient = project_ranking.historical_consistency([100, 100], CONFIG)
        self.assertIsNone(insufficient["score"])

    def test_ranking_orders_by_project_score_and_marks_rank(self):
        projects = project_ranking.build_current_project_metrics(
            project_rows("selangor::low", "Low Project", nw=50)
            + project_rows("selangor::high", "High Project", nw=500),
            CONFIG, {"Low Project": 10, "High Project": 10}, "2026-12-16",
        )
        projects = project_ranking.apply_history_to_projects(projects, [], CONFIG, "2026-12")
        ranked = project_ranking.rank_project_rows(projects)
        self.assertEqual(ranked[0]["Rank"], 1)
        self.assertEqual(ranked[1]["Rank"], 2)
        self.assertGreaterEqual(
            ranked[0]["Project Investment Score"], ranked[1]["Project Investment Score"],
        )

    def test_best_url_prefers_active_listing(self):
        rows = project_rows()
        rows[0]["listing_status"] = "inactive"
        rows[1]["listing_status"] = "active"
        rows[1]["adjusted_score"] = 40
        rows[2]["listing_status"] = "active"
        rows[2]["adjusted_score"] = 80
        rows[2]["url"] = "https://example.test/best"
        projects = project_ranking.build_current_project_metrics(
            rows, CONFIG, {"Test Project": 10}, "2026-12-16",
        )
        self.assertEqual(projects[0]["Best Credible Listing URL"], "https://example.test/best")

    def test_suspicious_rate_uses_all_ads(self):
        rows = project_rows()
        rows.append(unit_row(99, credible="no", risk="HIGH", adjusted_score=0))
        rows.append(unit_row(100, credible="no", risk="CRITICAL", adjusted_score=0))
        projects = project_ranking.build_current_project_metrics(
            rows, CONFIG, {"Test Project": 10}, "2026-12-16",
        )
        project = projects[0]
        self.assertAlmostEqual(project["Suspicious Listing Rate (%)"], 2 / 7 * 100, places=1)
        self.assertEqual(project["Unique Credible Sale Units"], 5)

    def test_flatten_history_marks_unranked(self):
        project = {"Snapshot Month": "2026-12", "Rank": None, "Project Name": "Test"}
        rows = [{"snapshot_month": "2026-12", "metrics_json": (
            '{"Rank": null, "Project Name": "Test", "Unique Credible Sale Units": 1}'
        )}]
        flat = project_ranking.flatten_project_rows(rows)
        self.assertEqual(flat[0]["Rank"], "—")
        self.assertEqual(flat[0]["Snapshot Month"], "2026-12")


if __name__ == "__main__":
    unittest.main()
