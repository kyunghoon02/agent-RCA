import json
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from incident_platform.errors import PermanentProviderError
from incident_platform.slo_impact import FeatureSLO, SLOPrometheusClient, assess_slo_impact, counter_expression

CONFIG = Path(__file__).resolve().parents[1] / "config/examples/slo-checkout.json"


class SLOImpactTest(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(CONFIG.read_text())
        self.slo = FeatureSLO.parse(self.config)
        self.at = 3_000_000
        self.start = self.at - 900
        self.end = self.at - 300

    def assess(self, query):
        return assess_slo_impact(self.slo, query, as_of=self.at,
                                 incident_start=self.start, incident_end=self.end)

    def counts(self, expression, at):
        self.assertIn('namespace="shop"', expression)
        if at == self.end:
            self.assertIn("[600s]", expression)
        for name, count in {"requests": 1000, "bad": 20, "errors": 14, "slow": 10}.items():
            if f"({self.slo.counters[name]}{{" in expression:
                return count
        self.fail("unexpected query")

    def test_combined_impact_and_budget(self):
        result = self.assess(self.counts)
        self.assertEqual(result["priority"], "page")
        self.assertEqual(result["incident"]["affected_request_count"], 20)
        self.assertEqual(result["incident"]["affected_request_ratio"], 0.02)
        self.assertEqual(result["incident"]["error_request_count"], 14)
        self.assertEqual(result["incident"]["slow_request_count"], 10)
        self.assertEqual(result["budget"]["remaining_bad_requests"], 0)
        self.assertEqual(result["budget"]["overspent_bad_requests"], 19)
        self.assertEqual(result["budget"]["consumed_fraction"], 20)
        self.assertEqual(result["incident"]["users"]["status"], "not_configured")

    def test_missing_union_has_no_fallback(self):
        def query(expression, at):
            if self.slo.counters["bad"] in expression:
                return None
            return self.counts(expression, at)

        result = self.assess(query)
        self.assertEqual(result["priority"], "unknown")
        self.assertNotIn("affected_request_count", result["incident"])
        self.assertEqual(result["budget"]["reason"], "missing_or_sparse_samples")

    def test_zero_failures_and_low_traffic(self):
        healthy = self.assess(lambda expr, at: 1000 if "feature_requests_total" in expr else 0)
        self.assertEqual(healthy["priority"], "normal")
        self.assertEqual(healthy["budget"]["remaining_fraction"], 1)
        sparse = self.assess(lambda expr, at: 5 if "feature_requests_total" in expr else 0)
        self.assertEqual(sparse["priority"], "unknown")
        self.assertEqual(sparse["incident"]["reason"], "insufficient_requests")

    def test_rejects_inconsistent_union(self):
        def query(expression, at):
            return 25 if "feature_bad_requests_total" in expression else self.counts(expression, at)

        self.assertEqual(self.assess(query)["incident"]["reason"], "inconsistent_counts")

    def test_optional_aggregate_is_interval_scoped_and_independent(self):
        self.config["users"] = {"active": "interval_active_users", "affected": "interval_affected_users"}
        self.slo = FeatureSLO.parse(self.config)

        def query(expression, at):
            if "interval_" in expression:
                self.assertEqual(at, self.at)
                self.assertIn(f'incident_start="{self.start}"', expression)
                self.assertIn(f'incident_end="{self.end}"', expression)
                self.assertIn("== 1", expression)
                return 50 if "interval_active_users" in expression else 5
            return None

        incident = self.assess(query)["incident"]
        self.assertEqual(incident["status"], "unknown")
        self.assertEqual(incident["users"]["affected_user_ratio"], 0.1)

    def test_rejects_unscoped_and_injected_config(self):
        self.config["scope"]["feature"] = 'checkout"} or other{'
        with self.assertRaises(ValueError):
            FeatureSLO.parse(self.config)
        self.config["scope"] = {"service": "storefront", "feature": "checkout", "user_id": "abc"}
        with self.assertRaises(ValueError):
            FeatureSLO.parse(self.config)

    def test_counter_expression_checks_coverage_before_accepting_aggregate(self):
        expression = counter_expression(self.slo, "bad", 300)
        self.assertIn('latency_threshold_ms="500"', expression)
        self.assertIn("sum(increase(", expression)
        self.assertIn("min(count_over_time(", expression)
        self.assertIn(">= 16", expression)

    def test_transport_refuses_partial_or_labeled_results(self):
        class Transport:
            def get_json(self, url, **kwargs):
                assert urlsplit(url).path == "/api/v1/query"
                assert parse_qs(urlsplit(url).query)["time"] == ["42"]
                return self.payload

        transport = Transport()
        client = SLOPrometheusClient("http://localhost:9090", transport=transport)
        sample = {"metric": {}, "value": [42, "4.5"]}
        transport.payload = {"status": "success", "data": {"resultType": "vector", "result": [sample]}}
        self.assertEqual(client.query("sum(test)", 42), 4.5)
        transport.payload["warnings"] = ["private upstream text"]
        with self.assertRaisesRegex(PermanentProviderError, "^unusable SLO query response$"):
            client.query("sum(test)", 42)
        del transport.payload["warnings"]
        sample["metric"] = {"unexpected": "value"}
        with self.assertRaises(PermanentProviderError):
            client.query("sum(test)", 42)


if __name__ == "__main__":
    unittest.main()
