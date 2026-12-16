import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import history  # noqa: E402
import verification  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
with open(ROOT / "backend" / "config.yaml", encoding="utf-8") as handle:
    CONFIG = yaml.safe_load(handle)


def page_html(listing_id=101, status="ACT", price=600_000, name="Test Project"):
    page_data = {
        "data": {
            "listingData": {
                "listingId": listing_id,
                "statusCode": status,
                "price": price,
                "pricePretty": f"RM {price:,.0f}",
                "bedrooms": 3,
                "bathrooms": 2,
                "floorArea": 900,
                "propertyName": name,
                "localizedTitle": name,
                "url": "https://www.propertyguru.com.my/property-listing/test-101",
                "listingType": "SALE",
                "agent": {
                    "name": "Agent One", "license": "REN123",
                    "agencyName": "Agency One", "isVerified": True,
                },
            },
            "descriptionBlockData": {
                "title": "About this property", "subtitle": "Nice unit",
                "description": "Great <b>unit</b><br/>Near MRT. Guaranteed return?",
            },
            "detailsData": {
                "metatable": {"items": [
                    {"value": "Condominium for sale"},
                    {"value": "Completed in Jan 2019"},
                ]},
            },
            "propertyOverviewData": {
                "propertyInfo": {"price": {"priceType": "View to Offer"}},
            },
            "amenitiesData": {"data": []},
            "facilitiesData": {"data": []},
        }
    }
    payload = {"props": {"pageProps": {"pageData": page_data}}}
    return (
        '<html><head><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(payload)
        + "</script></head><body></body></html>"
    )


class DetailExtractionTests(unittest.TestCase):
    def test_active_detail_retains_fields(self):
        detail = verification.extract_listing_detail(
            page_html(), url="https://www.propertyguru.com.my/property-listing/a",
            final_url="https://www.propertyguru.com.my/property-listing/a",
            listing_id=101, fetched_at="2026-12-16T00:00:00Z",
        )
        self.assertEqual(detail["status"], "active")
        self.assertEqual(detail["title"], "Test Project")
        self.assertEqual(detail["headline"], "Nice unit")
        self.assertIn("Great unit", detail["description"])
        self.assertIn("Guaranteed return", detail["description"])
        self.assertEqual(detail["bedrooms"], 3)
        self.assertEqual(detail["price"], 600000)
        self.assertEqual(detail["agent_agency"], "Agency One")
        self.assertEqual(detail["agent_license"], "REN123")
        self.assertTrue(detail["content_hash"])
        self.assertIn("Condominium for sale", detail["details_json"])

    def test_redirected_or_inactive_detail_is_inactive(self):
        detail = verification.extract_listing_detail(
            page_html(listing_id=999),
            url="https://www.propertyguru.com.my/property-listing/a",
            final_url="https://www.propertyguru.com.my/property-listing/a",
            listing_id=101,
        )
        self.assertEqual(detail["status"], "inactive")
        detail = verification.extract_listing_detail(
            page_html(status="EXP"),
            url="https://www.propertyguru.com.my/property-listing/a",
            final_url="https://www.propertyguru.com.my/property-listing/a",
            listing_id=101,
        )
        self.assertEqual(detail["status"], "inactive")

    def test_detail_cache_avoids_refetch(self):
        class FakeResponse:
            status_code = 200
            url = "https://www.propertyguru.com.my/property-listing/a"
            text = page_html()
        class FakeScraper:
            calls = 0
            def get(self, *args, **kwargs):
                self.calls += 1
                return FakeResponse()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = str(Path(tmp.name) / "history.db")
        sc = FakeScraper()
        rows = [{"listing_id": 101, "url": "https://www.propertyguru.com.my/property-listing/a"}]
        first = verification.fetch_details(rows, [101], sc, CONFIG, db)
        second = verification.fetch_details(rows, [101], sc, CONFIG, db)
        self.assertEqual(sc.calls, 1)
        self.assertEqual(first["101"]["status"], "active")
        self.assertEqual(second["101"]["status"], "active")


class DeepSeekTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "history.db")
        history.create_history_schema(self.db)
        self.cfg = copy.deepcopy(CONFIG)
        self.cfg["verification"]["ai"]["base_url"] = "https://api.test"
        self.cfg["verification"]["ai"]["max_calls_per_run"] = 20
        self.cfg["verification"]["ai"]["max_retries"] = 2
        self.row = {
            "listing_id": 101, "project_name": "Test Project",
            "url": "https://www.propertyguru.com.my/property-listing/a",
            "price": 600_000, "area_sqft": 900, "bedrooms": 3,
            "risk_evidence": "{}", "credibility_score": 75,
            "risk_level": "MEDIUM", "monthly_rent": 3000,
            "net_worth_monthly": 200,
        }

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def response(content):
        class FakeResponse:
            status_code = 200
            def raise_for_status(self):
                return None
            def json(self):
                return {"choices": [{"message": {"content": content}}]}
        return FakeResponse()

    @staticmethod
    def valid(**overrides):
        data = {
            "classification": "REAL", "confidence": 0.95,
            "detected_red_flags": [], "evidence": ["listing page matches project"],
            "corrected_price_if_supported": None,
            "source_urls": ["https://www.propertyguru.com.my/property-listing/a"],
            "recommended_action": "PROCEED",
        }
        data.update(overrides)
        return json.dumps(data)

    def test_no_key_degrades_without_network(self):
        class Session:
            calls = 0
            def post(self, *a, **k):
                self.calls += 1
                raise AssertionError("must not call")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(self.cfg["verification"]["ai"]["api_key_env"], None)
            client = verification.DeepSeekClient(self.cfg, self.db, session=Session())
            self.assertFalse(client.available)
            result = client.call(self.row, {"content_hash": "abc"})
        self.assertEqual(result["error"], "api_not_configured")
        self.assertFalse(result["_meta"]["called"])

    def test_success_cache_and_apply(self):
        class Session:
            calls = 0
            def post(self, *a, **k):
                self.calls += 1
                return DeepSeekTests.response(DeepSeekTests.valid())
        session = Session()
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}):
            client = verification.DeepSeekClient(self.cfg, self.db, session=session,
                                                 sleep_func=lambda _: None)
            result = client.call(self.row, {"content_hash": "abc"})
            second = client.call(self.row, {"content_hash": "abc"})
        self.assertEqual(session.calls, 1)
        self.assertEqual(result["classification"], "REAL")
        self.assertTrue(second["_meta"]["cache"])
        verification.apply_ai_result(self.row, result, self.cfg)
        self.assertEqual(self.row["verification_status"], "AI_REVIEWED_REAL")
        self.assertEqual(self.row["verification_source"], "deepseek+deterministic")

    def test_invalid_json_and_http_retries(self):
        class InvalidSession:
            calls = 0
            def post(self, *a, **k):
                self.calls += 1
                return DeepSeekTests.response("not json")
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}):
            client = verification.DeepSeekClient(self.cfg, self.db, session=InvalidSession())
            result = client.call(self.row, {"content_hash": "x"})
        self.assertIn("error", result)

        class RetrySession:
            calls = 0
            def post(self, *a, **k):
                self.calls += 1
                if self.calls < 3:
                    class Fail:
                        status_code = 500
                    return Fail()
                return DeepSeekTests.response(DeepSeekTests.valid())
        retry = RetrySession()
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}):
            client = verification.DeepSeekClient(self.cfg, self.db, session=retry,
                                                 sleep_func=lambda _: None)
            result = client.call(self.row, {"content_hash": "retry"})
        self.assertEqual(retry.calls, 3)
        self.assertEqual(result["classification"], "REAL")

    def test_content_hash_cache_fallback_and_legacy_key(self):
        from backend import history as hist
        hist.put_ai_cache(
            self.db, "legacy-key", listing_id=101, provider="deepseek",
            model=self.cfg["verification"]["ai"]["model"],
            prompt_version=self.cfg["verification"]["ai"]["prompt_version"],
            content_hash="content-abc",
            response={
                "classification": "MISREPRESENTED", "confidence": 0.78,
                "detected_red_flags": ["bait price"], "evidence": ["comparable gap"],
                "corrected_price_if_supported": None, "source_urls": ["https://example.test"],
                "recommended_action": "MANUAL_VERIFY",
            },
            source_urls=["https://example.test"],
        )
        class Session:
            calls = 0
            def post(self, *a, **k):
                self.calls += 1
                raise AssertionError("cache fallback should prevent a request")
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}):
            client = verification.DeepSeekClient(self.cfg, self.db, session=Session())
            result = client.call(self.row, content_hash="content-abc")
        self.assertEqual(result["classification"], "MISREPRESENTED")
        self.assertEqual(result["_meta"].get("cache"), True)

    def test_listing_id_cache_fallback_when_detail_missing(self):
        from backend import history as hist
        hist.put_ai_cache(
            self.db, "no-detail-key", listing_id=101, provider="deepseek",
            model=self.cfg["verification"]["ai"]["model"],
            prompt_version=self.cfg["verification"]["ai"]["prompt_version"],
            content_hash="",
            response={
                "classification": "UNVERIFIED", "confidence": 0.55,
                "detected_red_flags": ["no detail"], "evidence": ["no detail page"],
                "corrected_price_if_supported": None, "source_urls": [],
                "recommended_action": "MANUAL_VERIFY",
            },
            source_urls=[],
        )
        class Session:
            def post(self, *a, **k):
                raise AssertionError("cache fallback should prevent a request")
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}):
            client = verification.DeepSeekClient(self.cfg, self.db, session=Session())
            result = client.call(self.row)
        self.assertEqual(result["classification"], "UNVERIFIED")
        self.assertEqual(result["_meta"].get("cache"), True)

    def test_budget_exhaustion_degrades(self):
        class Session:
            calls = 0
            def post(self, *a, **k):
                self.calls += 1
                return DeepSeekTests.response(DeepSeekTests.valid())
        self.cfg["verification"]["ai"]["max_calls_per_run"] = 1
        session = Session()
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}):
            client = verification.DeepSeekClient(self.cfg, self.db, session=session,
                                                 sleep_func=lambda _: None)
            first = client.call(self.row, {"content_hash": "one"})
            other = dict(self.row, listing_id=102)
            second = client.call(other, {"content_hash": "two"})
        self.assertEqual(first["classification"], "REAL")
        self.assertEqual(second["error"], "api_budget_exhausted")
        self.assertEqual(session.calls, 1)

    def test_invalid_response_schema_is_rejected(self):
        self.assertIsNone(verification.DeepSeekClient._validated_response({
            "classification": "UNKNOWN", "confidence": 2,
        }))
        self.assertIsNone(verification.DeepSeekClient._validated_response({
            "classification": "REAL", "confidence": "bad",
        }))
        valid = verification.DeepSeekClient._validated_response({
            "classification": "REAL", "confidence": 2,
            "detected_red_flags": [], "evidence": [], "source_urls": [],
            "corrected_price_if_supported": -5, "recommended_action": "whatever",
        })
        self.assertEqual(valid["confidence"], 1.0)
        self.assertIsNone(valid["corrected_price_if_supported"])
        self.assertEqual(valid["recommended_action"], "MANUAL_VERIFY")

    def test_ai_flag_marks_manual(self):
        verification.apply_ai_result(self.row, {
            "classification": "LELONG", "confidence": 0.9,
            "detected_red_flags": ["auction"], "evidence": ["bank lelong"],
            "corrected_price_if_supported": None, "source_urls": ["https://example.test"],
            "recommended_action": "STOP", "_meta": {"called": True},
        }, self.cfg)
        self.assertEqual(self.row["verification_status"], "AI_FLAGGED")
        self.assertEqual(self.row["requires_manual_verification"], "yes")

    def test_flag_confidence_threshold_distinguishes_manual(self):
        verification.apply_ai_result(self.row, {
            "classification": "MISREPRESENTED", "confidence": 0.75,
            "detected_red_flags": ["bait price"], "evidence": ["comparable gap"],
            "corrected_price_if_supported": None, "source_urls": [],
            "recommended_action": "MANUAL_VERIFY", "_meta": {"called": True},
        }, self.cfg)
        self.assertEqual(self.row["verification_status"], "AI_FLAGGED")
        self.row.pop("ai_classification", None)
        verification.apply_ai_result(self.row, {
            "classification": "MISREPRESENTED", "confidence": 0.65,
            "detected_red_flags": ["bait price"], "evidence": ["comparable gap"],
            "corrected_price_if_supported": None, "source_urls": [],
            "recommended_action": "MANUAL_VERIFY", "_meta": {"called": True},
        }, self.cfg)
        self.assertEqual(self.row["verification_status"], "MANUAL_REVIEW_REQUIRED")


if __name__ == "__main__":
    unittest.main()
