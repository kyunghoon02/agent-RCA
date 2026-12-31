import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from incident_platform.request_differential import compare_requests
from incident_platform.route_baseline import build_baselines, resolve_baselines


SCOPE = dict(environment="prod", cluster_id="cluster", namespace="shop", service="front")
START, END = "2026-12-14T00:00:00Z", "2026-12-21T00:00:00Z"


def observation(duration, **changes):
    return {
        "scope": SCOPE, "timestamp": "2026-12-14T00:30:00Z", "route": "/checkout",
        "outcome": "ok", "duration_ms": duration, "status_code": 200,
        "cache_status": "hit", "spans": [{"service": "front"}, {"service": "db"}],
        **changes,
    }


class RouteBaselineTests(unittest.TestCase):
    def test_selects_preincident_hour_and_excludes_other_scopes_and_incidents(self):
        rows = [observation(n) for n in range(1, 21)]
        rows += [
            observation(60, outcome="error", status_code=503, cache_status="miss"),
            observation(999, timestamp="2026-12-14T00:05:00Z"),
            observation(999, timestamp=END),
            observation(999, scope={**SCOPE, "namespace": "other"}),
            observation(999, timestamp="2026-12-14T01:15:00Z"),
            observation(10, route="/cold"),
        ]
        artifact = build_baselines(
            rows, scope=SCOPE, start=START, end=END,
            exclusions=[("2026-12-14T00:00:00Z", "2026-12-14T00:10:00Z")],
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            path.write_text(json.dumps(artifact), encoding="utf-8")
            settings = dict(enabled=True, artifact_path=str(path))
            baseline = resolve_baselines(settings, scope=SCOPE, start="2026-12-21T09:00:00+09:00")
            self.assertEqual(set(baseline), {"/checkout"})
            route = baseline["/checkout"]
            self.assertEqual(route["latency_ms"], dict(p50=10, p95=19, p99=20))
            self.assertEqual(route["latency_threshold_ms"], 19)
            self.assertEqual(route["request_count"], 21)
            self.assertEqual(route["status_counts"], {"200": 20, "503": 1})
            self.assertEqual(route["error_rate"], 1 / 21)
            self.assertEqual(route["cache_counts"], {"hit": 20, "miss": 1})
            self.assertEqual(route["dependency_call_counts"], {"db": 21})
            for start in ("2026-12-14T00:00:00Z", "2027-01-04T00:00:00Z",
                          "2026-12-21T01:00:00Z"):
                self.assertEqual(resolve_baselines(settings, scope=SCOPE, start=start), {})
            self.assertEqual(resolve_baselines(
                settings, scope={**SCOPE, "environment": "staging"}, start=END,
            ), {})
            self.assertEqual(resolve_baselines({**settings, "enabled": False}, scope=SCOPE, start=END), {})
            path.write_text("corrupt", encoding="utf-8")
            self.assertEqual(resolve_baselines(settings, scope=SCOPE, start=END), {})

    def test_mixed_cutoffs_keep_slo_and_pass_route_thresholds_to_propagation(self):
        requests = [
            observation(duration, route=route) for route, durations in (
                ("/checkout", (5, 25)), ("/read", (25, 45)), ("/cold", (45, 55)),
            ) for duration in durations
        ]
        with patch("incident_platform.request_propagation._counterfactual_route",
                   return_value={"status": "insufficient"}) as estimate:
            comparison = compare_requests(
                requests, services=["db"], latency_threshold_ms=50, min_samples=1,
                route_baselines={
                    "/checkout": {"latency_threshold_ms": 20},
                    "/read": {"latency_threshold_ms": 40},
                },
            )["db"]
        self.assertEqual([call.args[-1] for call in estimate.call_args_list], [20, 40, 50])
        self.assertEqual(
            [route["threshold_source"] for route in comparison["latency"]["routes"]],
            ["historical", "historical", "fixed"],
        )
        self.assertEqual(comparison["latency_slo"]["latency_threshold_ms"], 50)
        self.assertEqual(
            [item["affected_requests"] for item in comparison["latency_slo"]["routes"]], [0, 0, 1],
        )

    def test_empty_baselines_preserve_original_comparison(self):
        requests = [observation(10), observation(30)]
        kwargs = dict(services=["db"], latency_threshold_ms=20, min_samples=1)
        self.assertEqual(compare_requests(requests, **kwargs),
                         compare_requests(requests, **kwargs, route_baselines={}))


if __name__ == "__main__":
    unittest.main()
