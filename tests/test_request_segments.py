import json
import unittest

from incident_platform.request_samples import MAX_HTTP_REQUESTS, collect_request_batch
from incident_platform.request_segments import compare_segments
from tests import test_request_samples


def sample(version, *, route="internal-route", outcome="ok", duration=100, **segments):
    return {
        "route": route, "outcome": outcome, "duration_ms": duration,
        "segments": {"version": version, **segments},
    }


class SegmentComparisonTests(unittest.TestCase):
    def test_full_separation_at_live_budget_survives_correction(self):
        healthy = sample("private-release-a", region="zone-a", datastore_instance="db-a",
                         external_dependency="dep-a", cache_hit=True, db_call_count=0)
        failed = sample("private-release-b", outcome="error", region="zone-b",
                        datastore_instance="db-b", external_dependency="dep-b",
                        cache_hit=False, db_call_count=5000)
        rows = compare_segments([healthy] * 8 + [failed] * 8, latency_threshold_ms=None)
        self.assertEqual(len(rows), 12)
        self.assertEqual({row["delta"] for row in rows}, {-1, 1})
        self.assertTrue(all(row["adjusted_p_value"] > row["p_value"] for row in rows))
        self.assertTrue(all(row["adjusted_p_value"] < .05 for row in rows))
        self.assertTrue(all(row["status"] == "hypothesis" for row in rows))
        for secret in ("private-release", "internal-route", "db-a", "dep-b", "5000"):
            self.assertNotIn(secret, json.dumps(rows))

    def test_route_baseline_overrides_fixed_threshold_and_routes_stay_separate(self):
        normal = sample("one")
        slow = sample("two", duration=150)
        other = sample("three", route="unmatched", duration=150)
        baselines = {"internal-route": {"latency_threshold_ms": 120}}
        rows = compare_segments([normal] * 8 + [slow] * 8 + [other] * 8,
                                latency_threshold_ms=200, route_baselines=baselines)
        self.assertEqual({(row["route_index"], row["cohort"]) for row in rows}, {(1, "slow")})
        self.assertEqual(compare_segments([normal] * 8 + [other] * 8, latency_threshold_ms=120), [])

    def test_missing_small_and_weak_exposures_do_not_become_signals(self):
        healthy = sample("normal")
        failed = sample("variant", outcome="error")
        missing = sample(None, outcome="error")
        for affected in (
            [failed] * 6 + [missing] * 2,
            [failed] * 2 + [sample("normal", outcome="error")] * 6,
            [failed] * 4 + [sample("normal", outcome="error")] * 4,
            [failed] * 4,
        ):
            with self.subTest(affected=affected):
                self.assertEqual(compare_segments([healthy] * 8 + affected,
                                                  latency_threshold_ms=None), [])


class SegmentCollectionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_request_samples.RequestSamplesTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def test_opt_in_typing_and_bounded_request_segments(self):
        fixture = self.fixture
        failed = fixture.traces[fixture.failed]["batches"]
        failed[0]["resource"]["attributes"].extend(fixture.attrs({
            "service.version": "private-release", "cloud.region": "customer@example.org",
        }))
        fixture.root(fixture.failed)["attributes"].extend([
            {"key": "db.call_count", "value": {"intValue": "0"}},
            {"key": "cache.hit", "value": {"boolValue": True}},
        ])
        db, remote = failed[1]["scopeSpans"][0]["spans"]
        db.update(kind=3, attributes=fixture.attrs({
            "db.system.name": "postgresql", "db.instance.id": "private-db",
            "db.query.text": "SELECT secret FROM customers",
        }))
        remote.update(kind="SPAN_KIND_CLIENT", attributes=fixture.attrs({
            "service.peer.name": "private-external",
        }))
        settings = fixture.config["investigation"]["differential"]
        settings["segments"] = {"enabled": "true"}
        self.assertNotIn("segments", fixture.collect()[0])
        settings["segments"]["enabled"] = True
        failed = fixture.collect()[0]
        self.assertEqual(failed["segments"], {
            "version": "group-1", "cache_hit": True, "db_call_count": 0,
            "datastore_instance": "group-1", "external_dependency": "group-1",
        })
        for private in ("private-release", "customer@example.org", "private-db",
                        "SELECT secret", "private-external"):
            self.assertNotIn(private, json.dumps(failed))

    def test_dynamic_route_threshold_keeps_original_http_budget(self):
        fixture = self.fixture
        fixture.populate_cohorts((("fast", 100, 200), ("slow", 150, 200)))
        settings = fixture.config["investigation"]["differential"]
        settings.update(latency_threshold_ms=200, segments={"enabled": True},
                        _resolved_baselines={"order": {"latency_threshold_ms": 120}})
        result = fixture.collect(collect_request_batch)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["http_requests"], MAX_HTTP_REQUESTS)
        for (_, query, _), operator in zip(fixture.requests[:2], ("<", ">=")):
            expression = query["q"][0]
            self.assertIn(f'span.http.route = "/order/{{id}}" && span:duration {operator} 120000000ns',
                          expression)
            self.assertIn(f'span.http.route = "/health" && span:duration {operator} 200000000ns',
                          expression)
